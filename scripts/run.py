"""Start only a loopback server; the per-launch API capability stays out of HTTP URLs."""

import argparse
import os
import secrets
import sys
from uuid import UUID
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description="Email Messenger — local prototype, SMTP opt-in")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path, default=ROOT / ".local-data")
    parser.add_argument(
        "--enable-smtp",
        action="store_true",
        help="Enable user-initiated SMTP after explicit live-test approval",
    )
    parser.add_argument(
        "--allow-sent-append",
        metavar="ACCOUNT_ID:REQUEST_UUID",
        help="Single-message APPEND capability; use only after separate user approval",
    )
    parser.add_argument(
        "--auto-sent-account",
        action="append",
        default=[],
        metavar="ACCOUNT_ID",
        help="Opt in NEW sends for one account to durable Sent persistence; repeat for each approved account",
    )
    args = parser.parse_args()
    if any(
        len(value) != 32 or any(c not in "0123456789abcdef" for c in value)
        for value in args.auto_sent_account
    ):
        parser.error("--auto-sent-account needs an opaque 32-character account ID")
    append_scope = None
    if args.allow_sent_append:
        try:
            account_id, request_id = args.allow_sent_append.split(":", 1)
            if len(account_id) != 32 or any(c not in "0123456789abcdef" for c in account_id):
                raise ValueError
            append_scope = (account_id, str(UUID(request_id)))
        except ValueError:
            parser.error("--allow-sent-append needs ACCOUNT_ID:REQUEST_UUID")
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")
    dist = ROOT / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        parser.error("Build frontend first: cd frontend && npm ci && npm run build")
    # Cache files contain email content; restrict defaults for files we create.
    os.umask(0o077)
    from backend.app import create_app
    from backend.storage import Store
    from backend.diagnostics import configure
    import uvicorn

    configure()
    token = secrets.token_urlsafe(32)
    app = create_app(
        store=Store(args.data_dir / "mail.sqlite3"),
        token=token,
        port=args.port,
        frontend_dir=dist,
        sending_enabled=args.enable_smtp,
        sent_append_scope=append_scope,
        automatic_sent_accounts=args.auto_sent_account,
    )
    print(
        "\nEmail Messenger — локальный режим. SMTP: " + ("включён" if args.enable_smtp else "выключен"),
        flush=True,
    )
    print(
        "Автосохранение Sent: "
        + ("разрешено для выбранных аккаунтов" if args.auto_sent_account else "выключено"),
        flush=True,
    )
    print("Откройте приватную ссылку в браузере. Не публикуйте её:", flush=True)
    print(f"http://127.0.0.1:{args.port}/#token={token}\n", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
