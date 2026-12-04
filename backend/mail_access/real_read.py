"""Local QA: existing M1 IMAP over reviewed, pinned TLS egress. No SMTP or APPEND."""

import imaplib
import ipaddress
import re
import socket
import ssl
from urllib.parse import urlsplit

from .probe_budget import CURRENT_PROBE
from ..timing import span
from ..auth.oidc import AuthFailure
from ..provider import ImapAdapter
from ..models import ProviderError
from ..provider_config import get_profile, PROFILES


class ImapEgress:
    endpoints = frozenset((p.imap_host, p.imap_port) for p in PROFILES.values())

    def __init__(self, resolver=None, socket_factory=None):
        self.resolver = resolver or socket.getaddrinfo
        self.socket_factory = socket_factory or socket.socket

    @staticmethod
    def public(address):
        try:
            if "%" in address:
                return False
            ip = ipaddress.ip_address(address)
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                return False
            if isinstance(ip, ipaddress.IPv6Address):
                if ip.ipv4_mapped:
                    return ImapEgress.public(str(ip.ipv4_mapped))
                if any(
                    ip in ipaddress.ip_network(prefix)
                    for prefix in ["64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32"]
                ):
                    return False
            return True
        except ValueError:
            return False

    def socket(self, host, port, context, checkpoint):
        if (host, port) not in self.endpoints:
            raise AuthFailure("mail_endpoint_forbidden", 403)
        if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
            raise AuthFailure("mail_tls_required", 403)
        context.minimum_version = max(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        checkpoint()
        with span("dns"):
            budget = CURRENT_PROBE.get()
            resolve = self.resolver if budget is None else lambda *a, **k: budget.resolve(self.resolver, *a, **k)
            answers = resolve(
                host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
            )
        if not answers:
            raise AuthFailure("mail_dns_forbidden", 403)
        # Validate the complete answer set; never reconnect using the hostname after this check.
        for family, kind, protocol, _, address in answers:
            if (
                family not in {socket.AF_INET, socket.AF_INET6}
                or kind != socket.SOCK_STREAM
                or protocol != socket.IPPROTO_TCP
                or address[1] != port
                or not self.public(address[0])
                or (family == socket.AF_INET6 and address[3] != 0)
            ):
                raise AuthFailure("mail_dns_forbidden", 403)
        family, kind, protocol, _, address = answers[0]
        checkpoint()
        raw = self.socket_factory(family, kind, protocol)
        try:
            raw.settimeout(20)
            if budget is not None:
                budget.track(raw)
            with span("tcp"):
                raw.connect(address)  # numeric pinned destination; no second DNS lookup
            checkpoint()
            with span("tls"):
                if budget is None:
                    return context.wrap_socket(raw, server_hostname=host)
                secured = context.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
                budget.track(secured)
                secured.do_handshake()
                return secured
        except BaseException:
            raw.close()
            raise

    def client(self, profile, checkpoint, *, allow_append=False):
        egress = self

        class PinnedIMAP(imaplib.IMAP4_SSL):
            def _mesg(self, *args, **kwargs):
                pass  # never emit raw protocol lines, even if global imaplib.Debug changes

            def __init__(self, *args, **kwargs):
                self.remaining = 32 * 1024 * 1024
                self.cleanup = False
                super().__init__(*args, **kwargs)

            def read(self, size):
                if size < 0 or size > self.remaining:
                    raise ProviderError(
                        "Превышен лимит загрузки; кеш сохранён.",
                        reason_code="read_budget_exceeded",
                        error_type="response",
                    )
                result = super().read(size)
                self.remaining -= len(result)
                return result

            def readline(self):
                result = super().readline()
                self.remaining -= len(result)
                if self.remaining < 0:
                    raise ProviderError(
                        "Превышен лимит загрузки; кеш сохранён.",
                        reason_code="read_budget_exceeded",
                        error_type="response",
                    )
                return result

            def _command(self, name, *args):
                command = name.upper()
                if command not in (
                    {"CAPABILITY", "LOGIN", "LIST", "EXAMINE", "UID", "LOGOUT"}
                    | ({"APPEND"} if allow_append else set())
                ) or (command == "UID" and (not args or str(args[0]).upper() not in {"SEARCH", "FETCH"})):
                    raise ProviderError(
                        "Операция недоступна в режиме чтения.",
                        reason_code="read_only_command",
                        error_type="security",
                    )
                if command != "LOGOUT":
                    checkpoint()
                self.cleanup = command == "LOGOUT"
                try:
                    return super()._command(name, *args)
                finally:
                    self.cleanup = False

            def send(self, data):
                if not self.cleanup:
                    checkpoint()  # includes APPEND literal after server continuation
                return super().send(data)

            def _create_socket(self, timeout):
                return egress.socket(self.host, self.port, self.ssl_context, checkpoint)

            def login(self, user, password):
                try:
                    checkpoint()  # revoke during DNS/TLS cannot release credentials
                    return super().login(user, password)
                except (AuthFailure, ProviderError):
                    # M1 sanitizes protocol errors; a policy refusal must also release
                    # the already established TLS connection before propagating.
                    try:
                        self.shutdown()
                    except OSError:
                        pass
                    raise

        return PinnedIMAP


class RealReadTransports:
    real_mail = True
    read_only = True

    def __init__(self, *, network_authorized=False, approved_mailboxes=(), egress=None):
        if (
            type(network_authorized) is not bool
            or not isinstance(approved_mailboxes, (list, tuple, set))
            or len(approved_mailboxes) > 5
        ):
            raise ValueError("Invalid local mail QA configuration")
        self.network_authorized = network_authorized
        self.approved = frozenset(self.address(a).casefold() for a in approved_mailboxes)
        self.egress = egress or ImapEgress()
        if network_authorized and not self.approved:
            raise ValueError("Explicit approved test mailbox required")

    @classmethod
    def local_config(cls, value, security):
        if (
            not security.local_test
            or urlsplit(security.origin).hostname not in {"localhost", "127.0.0.1"}
            or value.get("synthetic_mail")
        ):
            raise ValueError("Real mail QA requires separate loopback test mode")
        return cls(
            network_authorized=value.get("mail_network_authorized", False),
            approved_mailboxes=value.get("approved_test_mailboxes", []),
        )

    @staticmethod
    def address(email):
        if (
            not isinstance(email, str)
            or len(email) > 254
            or not re.fullmatch(
                r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}",
                email,
            )
        ):
            raise AuthFailure("mail_address_invalid", 422)
        return email

    def validate(self, email, provider, password=None):
        get_profile(provider)  # static provider ID; never infer provider from account name/domain
        if self.address(email).casefold() not in self.approved:
            raise AuthFailure("mailbox_not_approved", 403)
        if password is not None and (
            not password or len(password) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in password)
        ):
            raise AuthFailure("mail_credentials_invalid", 422)

    def enrollment(self):
        if not self.network_authorized:
            raise AuthFailure("mail_network_disabled", 403)

    def reader(self, email, password, *, owner, account_id, provider, checkpoint):
        self.validate(email, provider, password)
        profile = get_profile(provider)

        def allowed():
            self.enrollment()
            checkpoint()

        # The mail protocol/normalization is the existing M1 implementation.
        return ImapAdapter(
            email, password, profile=profile, connection_factory=self.egress.client(profile, allowed)
        )

    def sender(self, *args, **kwargs):
        raise AuthFailure("real_send_disabled", 403)

    def sent(self, *args, **kwargs):
        raise AuthFailure("real_send_disabled", 403)
