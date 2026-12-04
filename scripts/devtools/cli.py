"""Idempotent loopback development lifecycle. Private state is never printed or replaced."""

import argparse
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tarfile
import time
import urllib.request
import urllib.parse
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.fernet import Fernet
from realm import realm_definition

REPO = Path(__file__).resolve().parents[2]
ROOT = (
    Path(
        os.environ.get(
            "EM_DEV_ROOT",
            str(Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "email-messenger-dev"),
        )
    )
    .expanduser()
    .resolve()
)


def private(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(value if isinstance(value, bytes) else json.dumps(value).encode())


def config():
    return json.loads((ROOT / "config.json").read_text())


def request(path, data=None, token=None, method=None, form=False):
    cfg = config()
    base = cfg["oidc"]["issuer"].split("/realms/")[0]
    context = ssl.create_default_context(cafile=cfg["oidc"].get("identity_ca_file", cfg["tls_cert"]))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
    )
    headers = {"Content-Type": "application/x-www-form-urlencoded" if form else "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    raw = (
        None
        if data is None
        else (urllib.parse.urlencode(data).encode() if form else json.dumps(data).encode())
    )
    with opener.open(
        urllib.request.Request(base + path, raw, headers, method=method), timeout=10
    ) as response:
        return json.loads(response.read() or "{}")


def admin():
    credentials = json.loads((ROOT / "secrets/bootstrap.json").read_text())
    return request(
        "/realms/master/protocol/openid-connect/token",
        dict(client_id="admin-cli", grant_type="password", **credentials),
        form=True,
    )["access_token"]


def valid_root():
    disposable = os.environ.get("EM_DEV_ALLOW_DISPOSABLE") == "1" and ROOT.name.startswith(
        "email-messenger-dev-test-"
    )
    if ROOT == REPO or ROOT.is_relative_to(REPO) or (ROOT.is_relative_to(Path("/tmp")) and not disposable):
        raise RuntimeError(
            "Корень dev должен быть вне Git и /tmp; tests используют отдельный explicit disposable root"
        )
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if ROOT.is_symlink() or ROOT.stat().st_mode & 0o077:
        raise RuntimeError("Dev root должен быть private (0700)")


def prepare():
    valid_root()
    if (ROOT / "config.json").exists():
        cfg = config()
        if not cfg.get("persistent_development") or cfg["development_root"] != str(ROOT):
            raise RuntimeError("Это не собственная persistent dev config")
        for name in ["key_file", "tls_key", "tls_cert"]:
            if not Path(cfg[name]).is_file():
                raise RuntimeError("Ключ/сертификат отсутствует; автоматически не заменяется")
        return
    if any((ROOT / name).exists() for name in ["control", "secrets", "tls"]):
        raise RuntimeError("Незавершённый root: требуется проверка; данные не перезаписаны")
    for name in ["secrets", "tls", "run", "logs", "runtime"]:
        (ROOT / name).mkdir(mode=0o700, exist_ok=True)
    bff = int(os.environ.get("EM_DEV_BFF_PORT", "19443"))
    idp = int(os.environ.get("EM_DEV_IDP_PORT", "19444"))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Email Messenger local development")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc) - timedelta(minutes=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .sign(key, hashes.SHA256())
    )
    private(ROOT / "tls/server.pem", cert.public_bytes(serialization.Encoding.PEM))
    private(
        ROOT / "tls/server.key",
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ),
    )
    private(ROOT / "secrets/vault.key", Fernet.generate_key())
    private(
        ROOT / "secrets/bootstrap.json",
        {"username": "em-local-operator", "password": secrets.token_urlsafe(40)},
    )
    private(
        ROOT / "secrets/observer.json",
        {"client_id": "email-messenger-session-observer", "client_secret": secrets.token_urlsafe(48)},
    )
    private(
        ROOT / "config.json",
        dict(
            persistent_development=True,
            development_root=str(ROOT),
            self_service_registration=os.environ.get("EM_DEV_ALLOW_DISPOSABLE") != "1",
            personal_mail_enabled=os.environ.get("EM_DEV_ALLOW_DISPOSABLE") != "1",
            self_service_limit=100,
            port=bff,
            idp_port=idp,
            tls_cert=str(ROOT / "tls/server.pem"),
            tls_key=str(ROOT / "tls/server.key"),
            control_dir=str(ROOT / "control"),
            key_file=str(ROOT / "secrets/vault.key"),
            observer_file=str(ROOT / "secrets/observer.json"),
            oidc=dict(
                origin=f"https://localhost:{bff}",
                issuer=f"https://localhost:{idp}/realms/email-messenger-dev",
                client_id="email-messenger-web",
                client_secret=secrets.token_urlsafe(48),
                local_test=True,
                session_lifecycle=True,
                identity_ca_file=str(ROOT / "tls/server.pem"),
                recovery_codes=True,
            ),
        ),
    )

    from local_tls import issue_leaf

    issue_leaf(config(), ROOT, private)


def dependencies():
    for binary in ["java", "node", "npm"]:
        if not shutil.which(binary):
            raise RuntimeError("Нет зависимости: " + binary)
    for package in ["fastapi", "authlib", "cryptography", "uvicorn"]:
        __import__(package)


def distribution():
    target = ROOT / "runtime/keycloak-26.8.2"
    if not (target / "bin/kc.sh").is_file():
        candidates = [
            os.environ.get("EM_KEYCLOAK_ARCHIVE", ""),
            str(Path.home() / ".cache/email-messenger/keycloak-26.8.2.tar.gz"),
            "/tmp/email-messenger-n11-spike/keycloak.tar.gz",
        ]
        archive = next((Path(p) for p in candidates if p and Path(p).is_file()), None)
        if archive is None:
            raise RuntimeError(
                "Нужен официальный Keycloak 26.8.2 archive: задайте EM_KEYCLOAK_ARCHIVE (только первая установка)"
            )
        with tarfile.open(archive) as tar:
            for member in tar.getmembers():
                if (
                    not member.name.startswith("keycloak-26.8.2/")
                    or member.issym()
                    or member.islnk()
                    or ".." in Path(member.name).parts
                ):
                    raise RuntimeError("Недопустимый архив Keycloak")
            members = [m for m in tar.getmembers() if not m.name.startswith("keycloak-26.8.2/data/")]
            tar.extractall(ROOT / "runtime", members=members, filter="data")
        private(ROOT / "runtime/archive.sha256", hashlib.sha256(archive.read_bytes()).hexdigest().encode())
    version = subprocess.run(
        [str(target / "bin/kc.sh"), "--version"], capture_output=True, text=True, check=True
    )
    if "Keycloak 26.8.2" not in version.stdout.splitlines():
        raise RuntimeError("Требуется Keycloak 26.8.2")
    shutil.copytree(
        REPO / "keycloak/themes/email-messenger", target / "themes/email-messenger", dirs_exist_ok=True
    )
    return target


def owned(name):
    path = ROOT / "run" / f"{name}.pid"
    if not path.exists():
        return None
    pid = int(path.read_text())
    try:
        command = Path(f"/proc/{pid}/cmdline").read_bytes()
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return None
    if not command or state == "Z":
        return None
    if str(ROOT).encode() not in command or not any(
        s in command for s in [b"keycloak", b"run_web.py", b"protocol_web.py"]
    ):
        raise RuntimeError("PID ownership mismatch; процесс не тронут")
    return pid


def stop(name):
    pid = owned(name)
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(1200):
            if not owned(name):
                return
            time.sleep(0.1)
        raise RuntimeError("Не завершился собственный процесс; force kill не применяется")


def start(name, command, env=None):
    if owned(name):
        return
    cfg = config()
    port = cfg["idp_port"] if name == "idp" else cfg["port"]
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
    fd = os.open(ROOT / "logs" / f"{name}.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as log:
        child = subprocess.Popen(
            command, cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
        )
    path = ROOT / "run" / f"{name}.pid"
    path.write_text(str(child.pid))
    path.chmod(0o600)
    for _ in range(120):
        if not owned(name):
            raise RuntimeError("Сервис завершился: используйте dev doctor/logs")
        try:
            if name == "idp":
                request("/realms/master/.well-known/openid-configuration")
            else:
                context = ssl.create_default_context(
                    cafile=cfg["oidc"].get("identity_ca_file", cfg["tls_cert"])
                )
                with urllib.request.urlopen(
                    cfg["oidc"]["origin"] + "/auth/options", context=context, timeout=1
                ) as r:
                    assert r.status == 200
            return
        except (OSError, ValueError):
            time.sleep(0.5)
    raise RuntimeError("Сервис не готов: используйте dev doctor; данные сохранены")


def provision():
    if (ROOT / "provisioned.json").exists():
        value = request("/admin/realms/email-messenger-dev", token=admin())
        if value.get("browserFlow") != "em-browser" or not value.get("registrationAllowed"):
            raise RuntimeError("Realm drift: настройки не перезаписываются автоматически")
        return
    cfg = config()
    observer = json.loads(Path(cfg["observer_file"]).read_text())
    token = admin()
    realm = "/admin/realms/email-messenger-dev"
    try:
        request(realm, token=token)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        request(
            "/admin/realms",
            realm_definition(cfg["oidc"]["origin"], cfg["oidc"]["client_secret"], observer["client_secret"]),
            token,
        )
    actions = request(realm + "/authentication/required-actions", token=token)
    for action in actions:
        if action["alias"] in {"CONFIGURE_TOTP", "CONFIGURE_RECOVERY_AUTHN_CODES"}:
            action.update(enabled=True, defaultAction=True)
            request(
                realm + "/authentication/required-actions/" + action["alias"], action, token, method="PUT"
            )
    clients = request(realm + "/clients", token=token)
    resource = next(c for c in clients if c["clientId"] == "realm-management")
    reader = next(c for c in clients if c["clientId"] == observer["client_id"])
    account = request(realm + "/clients/" + reader["id"] + "/service-account-user", token=token)
    roles = [
        request(realm + "/clients/" + resource["id"] + "/roles/" + name, token=token)
        for name in ["view-users"]
    ]
    request(realm + "/users/" + account["id"] + "/role-mappings/clients/" + resource["id"], roles, token)
    from registration import configure

    configure(request, token)
    private(ROOT / "provisioned.json", {"version": 1, "realm": "email-messenger-dev"})


def activate(username, developer):
    cfg = config()
    users = request(
        "/admin/realms/email-messenger-dev/users?"
        + urllib.parse.urlencode({"username": username, "exact": "true"}),
        token=admin(),
    )
    if len(users) != 1:
        raise RuntimeError("Профиль ещё не зарегистрирован или имя неоднозначно")
    from backend.auth.control import ControlStore
    from backend.development import Development

    store = ControlStore(Path(cfg["control_dir"]) / "identity.sqlite3", Path(cfg["key_file"]).read_bytes())
    Development(cfg, store)
    with store.lock, store.db:
        store.db.execute(
            "INSERT INTO dev_admissions VALUES(?,?,?,?) ON CONFLICT(issuer,subject) DO UPDATE SET enabled=1,developer=excluded.developer",
            (cfg["oidc"]["issuer"], users[0]["id"], 1, int(developer)),
        )
    store.close()
    print("Локальная активация выполнена. Email НЕ помечен подтверждённым. Войдите через MFA.")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Email Messenger: постоянная локальная development-среда")
    parser.add_argument(
        "action",
        choices=[
            "up",
            "down",
            "status",
            "doctor",
            "logs",
            "activate",
            "backup",
            "restore",
            "password-reset",
            "registration",
            "tls",
            "mvp",
            "identity-devices",
        ],
    )
    parser.add_argument("value", nargs="?")
    parser.add_argument("--developer", action="store_true")
    parser.add_argument("--acknowledge-sensitive", action="store_true")
    args = parser.parse_args()
    valid_root()
    if args.action in {"backup", "restore"}:
        from backup import run

        with open(ROOT / "command.lock", "a+b") as command_lock:
            fcntl.flock(command_lock, fcntl.LOCK_EX)
            run(args, ROOT, owned)
        return
    if args.action in {"status", "doctor"}:
        dependencies()
        if not (ROOT / "config.json").exists():
            print("Среда ещё не создана: scripts/dev up")
            return
        cfg = config()
        print("Keycloak 26.8.2:", "работает" if owned("idp") else "остановлен")
        print("BFF:", "работает" if owned("bff") else "остановлен")
        print("Приложение:", cfg["oidc"]["origin"])
        print("Persistent root:", ROOT)
        if args.action == "doctor":
            prepare()
            for name in ["idp", "bff"]:
                if not owned(name):
                    print(name + ": сервис остановлен, данные сохранены")
                    continue
                try:
                    if name == "idp":
                        request("/realms/email-messenger-dev/.well-known/openid-configuration")
                    else:
                        context = ssl.create_default_context(
                            cafile=cfg["oidc"].get("identity_ca_file", cfg["tls_cert"])
                        )
                        with urllib.request.urlopen(
                            cfg["oidc"]["origin"] + "/auth/options", context=context, timeout=2
                        ) as response:
                            if response.status != 200:
                                raise RuntimeError("readiness")
                    print(name + ": TLS/readiness OK")
                except Exception:
                    raise RuntimeError(name + ": HTTPS/readiness недоступен; данные не менялись") from None
        return
    if args.action == "logs":
        for name in ["idp", "bff"]:
            print(
                name
                + ": "
                + ("работает" if owned(name) else "остановлен")
                + "; raw logs private, не экспортируются"
            )
            path = ROOT / "logs" / (name + ".log")
            if path.exists():
                lines = path.read_text(errors="replace").splitlines()[-200:]
                print(
                    "  последние <=200 строк: warnings=",
                    sum("WARN" in line or "Warning" in line for line in lines),
                    "errors=",
                    sum("ERROR" in line or "Traceback" in line for line in lines),
                )
        return
    if args.action == "identity-devices":
        if not args.acknowledge_sensitive:
            raise RuntimeError(
                "Подтвердите additive N4 rollout: --acknowledge-sensitive. Existing Web sessions потребуют MFA; mail/user identities не меняются."
            )
        with open(ROOT / "command.lock", "a+b") as command_lock:
            fcntl.flock(command_lock, fcntl.LOCK_EX)
            if not owned("idp"):
                raise RuntimeError(
                    "Запустите существующий dev IdP через scripts/dev up; realm не пересоздаётся"
                )
            stop("bff")
            from identity_devices import configure

            configure(request, admin(), config(), ROOT)
        print(
            "N4 client/device gate configured additively; no users/mail/keys migrated. Run scripts/dev up. New MFA required for Web sessions."
        )
        return
    if args.action == "mvp":
        with open(ROOT / "command.lock", "a+b") as command_lock:
            fcntl.flock(command_lock, fcntl.LOCK_EX)
            if owned("idp") or owned("bff"):
                raise RuntimeError("Сначала остановите сервисы: scripts/dev down")
            from mvp import enable

            enable(config(), ROOT)
        return
    if args.action == "tls":
        with open(ROOT / "command.lock", "a+b") as command_lock:
            fcntl.flock(command_lock, fcntl.LOCK_EX)
            if owned("idp") or owned("bff"):
                raise RuntimeError("Сначала остановите сервисы: scripts/dev down")
            from local_tls import issue_leaf

            issue_leaf(config(), ROOT, private)
        return
    if args.action == "registration":
        lock = open(ROOT / "command.lock", "a+b")
        fcntl.flock(lock, fcntl.LOCK_EX)
        from registration import configure

        configure(request, admin())
        print(
            "Регистрация: username обязателен; email и имя необязательны. Пользователи и данные не изменялись."
        )
        return
    if args.action == "activate":
        lock = open(ROOT / "command.lock", "a+b")
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not args.value:
            raise RuntimeError("Укажите login зарегистрированного профиля")
        activate(args.value, args.developer)
        return
    if args.action == "password-reset":
        lock = open(ROOT / "command.lock", "a+b")
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not args.value:
            raise RuntimeError("Укажите login")
        password = getpass.getpass("Новый временный пароль (MFA не сбрасывается): ")
        if len(password) < 12:
            raise RuntimeError("Пароль слишком короткий")
        users = request(
            "/admin/realms/email-messenger-dev/users?"
            + urllib.parse.urlencode({"username": args.value, "exact": "true"}),
            token=admin(),
        )
        if len(users) != 1:
            raise RuntimeError("Профиль не найден")
        request(
            "/admin/realms/email-messenger-dev/users/" + users[0]["id"] + "/reset-password",
            {"type": "password", "value": password, "temporary": True},
            admin(),
            method="PUT",
        )
        print("Keycloak потребует новый пароль и прежний MFA.")
        return
    lock = open(ROOT / "command.lock", "a+b")
    fcntl.flock(lock, fcntl.LOCK_EX)
    if args.action == "down":
        stop("bff")
        stop("idp")
        print("Остановлено. Данные сохранены.")
        return
    dependencies()
    prepare()
    dist = distribution()
    cfg = config()
    if not (REPO / "frontend/dist/web.html").exists() or any(
        p.stat().st_mtime > (REPO / "frontend/dist/web.html").stat().st_mtime
        for p in (REPO / "frontend/src").rglob("*")
        if p.is_file()
    ):
        result = subprocess.run(
            ["npm", "run", "build", "--prefix", "frontend"], cwd=REPO, capture_output=True
        )
        if result.returncode:
            raise RuntimeError("Frontend build не прошёл; выполните npm run build --prefix frontend")
    credentials = json.loads((ROOT / "secrets/bootstrap.json").read_text())
    env = os.environ.copy()
    env.update(
        KC_BOOTSTRAP_ADMIN_USERNAME=credentials["username"],
        KC_BOOTSTRAP_ADMIN_PASSWORD=credentials["password"],
    )
    # Keep operator JVM/heap settings; the final property enforces loopback IPv4.
    env["JAVA_OPTS_APPEND"] = (env.get("JAVA_OPTS_APPEND", "") + " -Djava.net.preferIPv4Stack=true").strip()
    start(
        "idp",
        [
            str(dist / "bin/kc.sh"),
            "start",
            "--db=dev-file",
            "--http-host=127.0.0.1",
            "--http-enabled=false",
            f"--https-port={cfg['idp_port']}",
            f"--https-certificate-file={cfg['tls_cert']}",
            f"--https-certificate-key-file={cfg['tls_key']}",
            f"--hostname={cfg['oidc']['issuer'].split('/realms/')[0]}",
            f"--truststore-paths={cfg['oidc'].get('identity_ca_file', cfg['tls_cert'])}",
            "--spi-theme-cache-themes=false",
            "--spi-theme-cache-templates=false",
        ],
        env,
    )
    provision()
    launcher = "scripts/run_web.py"
    if os.environ.get("EM_DEV_TEST_PROTOCOL") == "1":
        if os.environ.get("EM_DEV_ALLOW_DISPOSABLE") != "1" or not ROOT.name.startswith(
            "email-messenger-dev-test-"
        ):
            raise RuntimeError("Protocol doubles require an explicit disposable dev-test root")
        launcher = "scripts/devtools/protocol_web.py"
    build = subprocess.run(
        ["git", "describe", "--always", "--dirty"], cwd=REPO, capture_output=True, text=True, timeout=2
    )
    bff_env = os.environ.copy()
    bff_env["EM_DEV_BUILD"] = build.stdout.strip() if build.returncode == 0 else "working-tree"
    start("bff", [str(REPO / ".venv/bin/python"), launcher, "--config", str(ROOT / "config.json")], bff_env)
    print("Email Messenger:", cfg["oidc"]["origin"])
    print(
        "Создайте свой профиль и настройте MFA в Keycloak. Developer выдаётся только оператором, не при регистрации."
    )
    print("Данные и ключи сохраняются; C1/C2 fixtures не импортируются.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(
            "Ошибка dev:",
            str(error)
            if isinstance(error, RuntimeError)
            else type(error).__name__ + " (private details suppressed)",
            file=sys.stderr,
        )
        sys.exit(1)
