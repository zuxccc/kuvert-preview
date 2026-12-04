"""HTTPS BFF; isolated Web workspaces only, never the existing local M1 database."""

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path, help="Private identity-only JSON configuration")
    args = parser.parse_args()
    os.umask(0o077)
    from backend.auth.control import ControlStore
    from backend.auth.oidc import WebConfig
    from backend.web_app import create_web_app
    import uvicorn

    if args.config.stat().st_mode & 0o077:
        raise SystemExit("Private Web configuration must not be group/world readable")
    value = json.loads(args.config.read_text())
    for name in ("key_file", "tls_key"):
        if Path(value[name]).stat().st_mode & 0o077:
            raise SystemExit("Private Web key files must not be group/world readable")
    security = WebConfig(**value["oidc"])
    if not (ROOT / "frontend/dist/web.html").is_file():
        raise SystemExit("Build frontend first")
    directory = Path(value["control_dir"]).resolve()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = ControlStore(directory / "identity.sqlite3", Path(value["key_file"]).read_bytes())
    from backend.mail_access.runtime import MailRuntime

    transports = None
    if value.get("synthetic_mail", False):
        if not security.local_test:
            raise SystemExit("Synthetic mail fixtures require explicit loopback test mode")
        from backend.mail_access.synthetic import SyntheticTransports

        transports = SyntheticTransports(
            ui_fixtures=bool(value.get("synthetic_mail_ui", False)),
            mailbox_root=directory / "synthetic-provider",
        )
    if value.get("real_mail_read", False):
        from backend.mail_access.real_send import RealMailTransports

        transports = RealMailTransports.local_config(value, security)
    development = None
    if value.get("persistent_development"):
        from backend.development import Development, DevelopmentTransports

        development = Development(value, store)
        transports = DevelopmentTransports(development)
    runtime = MailRuntime(store, directory / "mail-workspaces", transports=transports)
    app = create_web_app(
        security, store, frontend_dir=ROOT / "frontend/dist", mail_runtime=runtime, development=development
    )
    try:
        uvicorn.run(
            app,
            host="127.0.0.1",
            port=value["port"],
            ssl_keyfile=value["tls_key"],
            ssl_certfile=value["tls_cert"],
            access_log=False,
            proxy_headers=False,
            log_level="warning",
        )
    finally:
        store.close()


if __name__ == "__main__":
    main()
