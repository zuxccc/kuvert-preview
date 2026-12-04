"""Offline private backup; restore never overwrites existing state or imports a fixture silently."""

import json
import os
from pathlib import Path
import tarfile


def run(args, root, owned):
    if not args.value or not args.acknowledge_sensitive:
        raise RuntimeError(
            "Укажите файл и --acknowledge-sensitive: архив содержит ключи и MFA/почтовые данные"
        )
    if owned("idp") or owned("bff"):
        raise RuntimeError("Сначала dev down: backup/restore требуют остановленных сервисов")
    path = Path(args.value).expanduser().resolve()
    if args.action == "backup":
        if path.exists() or path.is_relative_to(root):
            raise RuntimeError("Архив должен быть новым файлом вне dev root")
        if any(p.is_symlink() for p in root.rglob("*")):
            raise RuntimeError("Backup не поддерживает symbolic links")
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as file, tarfile.open(fileobj=file, mode="w:gz") as tar:
            for name in [
                "config.json",
                "provisioned.json",
                "secrets",
                "tls",
                "control",
                "runtime/keycloak-26.8.2/data",
            ]:
                candidate = root / name
                if candidate.exists():
                    tar.add(candidate, arcname=name, recursive=True)
        print("Private backup создан (0600). Храните на защищённом томе; ключи включены.")
        return
    if any((root / name).exists() for name in ["config.json", "control", "secrets", "runtime"]):
        raise RuntimeError("Restore допустим только в новый пустой root; существующие данные не заменяются")
    with tarfile.open(path) as tar:
        for member in tar.getmembers():
            p = Path(member.name)
            if (
                p.is_absolute()
                or ".." in p.parts
                or member.issym()
                or member.islnk()
                or not (member.isfile() or member.isdir())
            ):
                raise RuntimeError("Недопустимый архив")
        tar.extractall(root, filter="data")
    for name in ["run", "logs"]:
        (root / name).mkdir(exist_ok=True)
    cfg = json.loads((root / "config.json").read_text())
    old = Path(cfg["development_root"])
    ca_path = Path(cfg["oidc"].get("identity_ca_file", cfg["tls_cert"]))
    for name in ["development_root", "key_file", "tls_key", "tls_cert", "observer_file", "control_dir"]:
        target = Path(cfg[name])
        cfg[name] = str(root / target.relative_to(old))
    cfg["oidc"]["identity_ca_file"] = str(root / ca_path.relative_to(old))
    (root / "config.json").write_text(json.dumps(cfg))
    for p in root.rglob("*"):
        p.chmod(0o700 if p.is_dir() else 0o600)
    print("Восстановлено в новый root; issuer/keys/идентичности сохранены. Старый экземпляр не тронут.")
