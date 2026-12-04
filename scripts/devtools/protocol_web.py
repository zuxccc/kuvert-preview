"""Disposable dev E2E only: actual Keycloak/BFF/M1, mail protocols replaced before startup."""

import os
from pathlib import Path
import sys

repo = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(repo), str(repo / "tests"), str(repo / "scripts")]
root = Path(os.environ.get("EM_DEV_ROOT", "")).resolve()
if os.environ.get("EM_DEV_ALLOW_DISPOSABLE") != "1" or not root.name.startswith("email-messenger-dev-test-"):
    raise SystemExit("Explicit disposable development root required")


def launch():
    from backend import development
    from test_real_mail_send import WireEgress
    import imaplib
    import smtplib

    def forbidden(*a, **k):
        raise RuntimeError("Real provider sockets forbidden in dev E2E")

    imaplib.IMAP4_SSL = forbidden
    smtplib.SMTP_SSL = forbidden
    Original = development.Development

    class ProtocolDevelopment(Original):
        protocol_fixture = True

        def __init__(self, value, store):
            super().__init__(value, store, WireEgress())

    development.Development = ProtocolDevelopment
    from run_web import main

    main()


if __name__ == "__main__":
    launch()
