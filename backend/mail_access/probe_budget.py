"""Read/probe-only wall-clock budget; never applied to SMTP SEND/APPEND."""
from contextvars import ContextVar
import queue
import socket
import threading
import time

CURRENT_PROBE = ContextVar('mail_onboarding_probe', default=None)
DNS_SLOTS = threading.BoundedSemaphore(4)
ONBOARD_PROBE_SECONDS = 60


class ProbeBudget:
    def __init__(self, seconds=ONBOARD_PROBE_SECONDS):
        self.deadline = time.monotonic() + seconds
        self.sockets = set()
        self.lock = threading.Lock()
        self.timer = threading.Timer(seconds, self.close)
        self.timer.daemon = True

    def check(self):
        if time.monotonic() >= self.deadline:
            raise TimeoutError('mail_read_deadline')

    def remaining(self):
        self.check()
        return min(20, self.deadline - time.monotonic())

    def track(self, sock):
        with self.lock:
            self.sockets.add(sock)
        self.check()
        sock.settimeout(self.remaining())
        return sock

    def close(self):
        with self.lock:
            sockets = list(self.sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def resolve(self, resolver, *args, **kwargs):
        # libc DNS is not cancellable. Bound both caller waiting and orphan DNS
        # workers; they receive static endpoint names, never mailbox credentials.
        self.check()
        if not DNS_SLOTS.acquire(blocking=False):
            raise TimeoutError('onboarding_dns_busy')
        result = queue.Queue(maxsize=1)

        def lookup():
            try:
                try:
                    result.put((True, resolver(*args, **kwargs)))
                except Exception as error:
                    result.put((False, error))
            finally:
                DNS_SLOTS.release()

        threading.Thread(target=lookup, daemon=True, name='mail-probe-dns').start()
        try:
            ok, value = result.get(timeout=self.remaining())
        except queue.Empty:
            raise TimeoutError('onboarding_dns_timeout') from None
        self.check()
        if not ok:
            raise value
        return value

    def __enter__(self):
        self.token = CURRENT_PROBE.set(self)
        self.timer.start()
        return self

    def __exit__(self, *exc):
        self.timer.cancel()
        self.close()
        CURRENT_PROBE.reset(self.token)
