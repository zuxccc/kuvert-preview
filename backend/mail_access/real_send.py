"""Explicit local QA SMTP/Sent capabilities over the existing M1 engines. Default OFF."""

import smtplib
from .real_read import ImapEgress, RealReadTransports
from ..auth.oidc import AuthFailure
from ..provider_config import PROFILES, get_profile
from ..sending import SMTPTransport, SendError, MAX_OUTGOING_MIME, check_mime_size
from ..sent_adapter import ImapSentAdapter


class SendEgress(ImapEgress):
    endpoints = ImapEgress.endpoints | frozenset((p.smtp_host, p.smtp_port) for p in PROFILES.values())

    def smtp_client(self, checkpoint):
        egress = self

        class PinnedSMTP(smtplib.SMTP_SSL):
            def _print_debug(self, *args):
                pass  # debug output must never expose AUTH, envelope or DATA

            def __init__(self, *args, **kwargs):
                self.remaining = 1024 * 1024
                self.in_data = False
                self.awaiting_body = False
                try:
                    super().__init__(*args, **kwargs)
                except BaseException:
                    self.close()
                    raise

            def _get_socket(self, host, port, timeout):
                try:
                    return egress.socket(host, port, self.context, checkpoint)
                except AuthFailure:
                    raise SendError(
                        "SMTP endpoint отклонён проверкой безопасности.", "smtp_endpoint_forbidden", "failed"
                    ) from None

            def getreply(self):
                if self.file is None:
                    raw = self.sock.makefile("rb")
                    client = self

                    class Budget:
                        def readline(self, size):
                            value = raw.readline(size)
                            client.remaining -= len(value)
                            if client.remaining < 0:
                                raise OSError("smtp_response_budget")
                            return value

                        def close(self):
                            raw.close()

                    self.file = Budget()
                code, message = super().getreply()
                if self.in_data and code == 354:
                    self.awaiting_body = True
                return code, message

            def send(self, value):
                if not self.in_data or self.awaiting_body:
                    try:
                        checkpoint()
                    except SendError:
                        self.close()
                        raise
                self.awaiting_body = False
                return super().send(value)

            def login(self, *args, **kwargs):
                checkpoint()
                return super().login(*args, **kwargs)

            def mail(self, *args, **kwargs):
                checkpoint()
                return super().mail(*args, **kwargs)

            def rcpt(self, *args, **kwargs):
                checkpoint()
                return super().rcpt(*args, **kwargs)

            def data(self, message):
                # No checkpoint after DATA: its factual ACK/outcome must survive revoke.
                checkpoint()
                self.in_data = True
                self.awaiting_body = False
                try:
                    return super().data(message)
                finally:
                    self.in_data = False
                    self.awaiting_body = False

        return PinnedSMTP


class RealMailTransports(RealReadTransports):
    def __init__(
        self,
        *,
        send_authorized=False,
        personal_delivery=False,
        approved_senders=(),
        approved_recipients=(),
        approved_providers=(),
        **kwargs,
    ):
        super().__init__(**kwargs)
        if type(send_authorized) is not bool:
            raise ValueError("Explicit send authorization required")
        if type(personal_delivery) is not bool:
            raise ValueError("Invalid delivery scope")
        self.personal_delivery = personal_delivery
        self.send_authorized = send_authorized
        self.senders = frozenset(self.address(a).casefold() for a in approved_senders)
        self.recipients = frozenset(self.delivery_address(a) for a in approved_recipients)
        self.providers = frozenset(approved_providers)
        if any(
            len(items) > 5 for items in [self.senders, self.recipients, self.providers]
        ) or not self.providers <= set(PROFILES):
            raise ValueError("Invalid send QA allowlist")
        if send_authorized and (
            not self.network_authorized
            or not self.senders
            or (not self.recipients and not self.personal_delivery)
            or not self.providers
            or not self.senders <= self.approved
        ):
            raise ValueError("Network, providers, approved senders and recipients required")
        if kwargs.get("egress") is None:
            self.egress = SendEgress()

    @classmethod
    def delivery_address(cls, value):
        cls.address(value)
        local, domain = value.rsplit("@", 1)
        return local + "@" + domain.lower()  # never conflate potentially distinct recipient local parts

    @property
    def read_only(self):
        return not self.send_authorized

    @classmethod
    def local_config(cls, value, security):
        # Reuse the C1 local-only checks; never upgrade a read config implicitly.
        RealReadTransports.local_config(value, security)
        if (
            "mail_send_authorized" in value
            and value.get("mail_network_authorized")
            and not value.get("approved_test_providers")
        ):
            raise ValueError("Explicit C2 provider allowlist required")
        return cls(
            network_authorized=value.get("mail_network_authorized", False),
            approved_mailboxes=value.get("approved_test_mailboxes", []),
            send_authorized=value.get("mail_send_authorized", False),
            approved_senders=value.get("approved_test_senders", []),
            approved_recipients=value.get("approved_test_recipients", []),
            approved_providers=value.get("approved_test_providers", []),
        )

    def validate(self, email, provider, password=None):
        super().validate(email, provider, password)
        if self.providers and provider not in self.providers:
            raise AuthFailure("mail_provider_not_approved", 403)

    def send_capability(self, email, provider):
        self.enrollment()
        if not self.send_authorized or email.casefold() not in self.senders or provider not in self.providers:
            raise AuthFailure("real_send_disabled", 403)

    def recipient_allowed(self, address):
        normalized = self.delivery_address(address)
        return self.personal_delivery or normalized in self.recipients

    def smtp_probe(self, email, password, *, provider, checkpoint):
        self.validate(email, provider, password)

        def allowed():
            self.enrollment()
            checkpoint()

        SMTPTransport(
            email,
            password,
            profile=get_profile(provider),
            connection_factory=self.egress.smtp_client(allowed),
        ).check_connection()

    def sender(self, email, password, *, owner, account_id, provider, checkpoint):
        self.validate(email, provider, password)
        self.send_capability(email, provider)

        def allowed():
            try:
                self.send_capability(email, provider)
                checkpoint()
            except AuthFailure:
                raise SendError(
                    "Отправка не начата: доступ отозван.", "permission_revoked", "failed"
                ) from None

        core = SMTPTransport(
            email,
            password,
            profile=get_profile(provider),
            connection_factory=self.egress.smtp_client(allowed),
        )
        transport = self

        class Sender:
            def send(self, prepared):
                allowed()
                check_mime_size(prepared.wire, MAX_OUTGOING_MIME if transport.personal_delivery else 1024 * 1024)
                if (
                    prepared.sender.casefold() != email.casefold()
                    or len(prepared.to) != 1
                    or prepared.cc
                    or prepared.bcc
                    or any(not transport.recipient_allowed(a) for a in prepared.to)
                ):
                    raise SendError(
                        "Адрес или размер письма не разрешён для этой проверки.",
                        "qa_recipient_forbidden",
                        "failed",
                    )
                return core.send(prepared)

        return Sender()

    def sent(self, email, password, *, owner, account_id, provider, checkpoint, allow_append=False):
        self.validate(email, provider, password)
        self.send_capability(email, provider)

        def allowed():
            self.send_capability(email, provider)
            checkpoint()

        core = ImapSentAdapter(
            email,
            password,
            profile=get_profile(provider),
            allow_append=allow_append,
            connection_factory=self.egress.client(get_profile(provider), allowed, allow_append=allow_append),
        )

        transport = self

        class Sent:
            def process(self, local, wire, claim=None):
                allowed()
                recipients = local.get("to", [])
                if (
                    local.get("from", {}).get("email", "").casefold() != email.casefold()
                    or len(recipients) != 1
                    or local.get("cc")
                    or local.get("bcc")
                    or any(
                        not transport.recipient_allowed(a.get("email", ""))
                        for a in recipients
                    )
                ):
                    raise AuthFailure("qa_recipient_forbidden", 403)
                if len(wire) > (MAX_OUTGOING_MIME if transport.personal_delivery else 1024 * 1024):
                    raise AuthFailure("mail_request_too_large", 413)
                return core.process(local, wire, claim)

        return Sent()
