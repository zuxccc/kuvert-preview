"""Synthetic sockets and DNS only; never OS vault or provider network."""
import socket
import threading
import time
import pytest
from backend.mail_access.probe_budget import ProbeBudget, CURRENT_PROBE


def test_watchdog_interrupts_blocked_io_and_context_is_reset():
    left, right = socket.socketpair()
    try:
        with ProbeBudget(0.04) as budget:
            assert CURRENT_PROBE.get() is budget
            budget.track(left)
            # Deadline watchdog closes even trickling/blocking reads, not only
            # the existing per-read timeout. A blocked socket may EOF or raise.
            try:
                assert left.recv(1) == b''
            except OSError:
                pass
            time.sleep(0.01)
            with pytest.raises(TimeoutError):
                budget.check()
        assert left.fileno() == -1
        assert CURRENT_PROBE.get() is None
    finally:
        left.close()
        right.close()


def test_dns_wait_is_bounded_and_late_lookup_cannot_revive_probe():
    release = threading.Event()
    finished = threading.Event()
    def resolver(*args):
        try:
            assert release.wait(2)
            return ['synthetic']
        finally:
            finished.set()
    try:
        with ProbeBudget(0.02) as budget:
            with pytest.raises(TimeoutError):
                budget.resolve(resolver, 'static-endpoint.example.test')
    finally:
        release.set()
    assert finished.wait(2)
    with pytest.raises(TimeoutError):
        budget.check()


def test_probe_egress_keeps_tls_pinning_and_tracks_handshake_socket():
    import ssl
    from backend.mail_access.real_read import ImapEgress
    class Wire:
        def __init__(self):
            self.closed = False
            self.handshakes = 0
        def settimeout(self, value):
            assert 0 < value <= 20
        def connect(self, address):
            assert address == ('93.184.216.34', 993)
        def shutdown(self, how):
            pass
        def close(self):
            self.closed = True
        def do_handshake(self):
            self.handshakes += 1
    raw, tls = Wire(), Wire()
    class Context:
        check_hostname = True
        verify_mode = ssl.CERT_REQUIRED
        minimum_version = ssl.TLSVersion.TLSv1_2
        def wrap_socket(self, wire, *, server_hostname, do_handshake_on_connect):
            assert wire is raw and server_hostname == 'imap.yandex.com'
            assert do_handshake_on_connect is False
            return tls
    egress = ImapEgress(
        resolver=lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', 993))],
        socket_factory=lambda *a: raw,
    )
    with ProbeBudget(1):
        assert egress.socket('imap.yandex.com', 993, Context(), lambda: None) is tls
        assert tls.handshakes == 1
    assert raw.closed and tls.closed
