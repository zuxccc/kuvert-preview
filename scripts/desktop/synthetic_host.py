"""Test-only pipe host: real M1 handlers/SQLite, fake providers. Not packaged."""

import asyncio
import contextlib
import logging
import os
from pathlib import Path
import sys


def main():
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(root / "tests"))
    from scripts.desktop.synthetic_smoke_entry import isolate

    isolate()
    from backend import desktop
    from test_backend import FakeProvider, FakeSecrets, message, snap
    from test_sending import FakeTransport

    import imaplib
    import smtplib
    from backend.sent_adapter import SentEvidence
    from backend.normalize import normalize

    def forbidden(*args, **kwargs):
        raise AssertionError("Provider sockets forbidden in Desktop synthetic fixture")

    imaplib.IMAP4_SSL = smtplib.SMTP_SSL = forbidden

    class Sent:
        def __init__(self, email, password, allow_append=False, **kwargs):
            self.email = email

        def process(self, local, wire, claim=None):
            if claim:
                claim()
            mail = normalize(wire, self.email, "Sent", "10", "99", ["\\Seen"], "sent")
            return SentEvidence("persisted", "synthetic_confirmed", "Sent", "10", "99", [mail])

    original = desktop.PipeAPI
    FakeProvider.snapshots = [
        snap([message("1", mid="<desktop@example.test>", subject="Desktop тема")]),
        snap([], "sent"),
    ]
    FakeTransport.calls, FakeTransport.failure, FakeTransport.callback = [], None, None
    if os.environ.get("N3_FAKE_SMTP_CRASH") == "1":
        FakeTransport.callback = lambda prepared: os._exit(17)

    def factory(store, **kwargs):
        return original(
            store,
            secret_store=FakeSecrets(),
            provider_factory=FakeProvider,
            transport_factory=FakeTransport,
            sent_factory=Sent,
        )

    logging.disable(logging.CRITICAL)
    desktop.PipeAPI = factory
    writer = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        asyncio.run(desktop.serve(sys.stdin, writer))


if __name__ == "__main__":
    main()
