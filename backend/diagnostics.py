"""Allowlisted sync telemetry: never serialize exceptions, requests or mail data."""

import contextvars
import imaplib
import json
import logging
import socket
import sqlite3
import ssl
import time
from uuid import uuid4

from .models import ProviderError
from . import metrics

LOGGER = logging.getLogger("email_messenger.sync")
CURRENT = contextvars.ContextVar("sync_attempt", default=None)
STAGES = {
    "lock",
    "credentials",
    "connect",
    "authenticate",
    "list_folders",
    "select_folder",
    "uidvalidity",
    "search",
    "fetch_size",
    "fetch_body",
    "fetch_headers",
    "normalize",
    "fetch_flags",
    "read_cache",
    "apply_snapshot",
    "complete",
    "cleanup",
}
REASONS = {
    "provider_error",
    "network_timeout",
    "connection_lost",
    "network_io",
    "dns_failed",
    "tls_verification_failed",
    "tls_failed",
    "authentication_failed",
    "protocol_error",
    "invalid_response",
    "list_failed",
    "select_failed",
    "uidvalidity_missing",
    "search_failed",
    "search_invalid",
    "fetch_size_failed",
    "message_too_large",
    "fetch_body_failed",
    "fetch_headers_failed",
    "fetch_flags_failed",
    "inbox_missing",
    "normalization_failed",
    "snapshot_rejected",
    "cache_write_failed",
    "cache_error_state_failed",
    "credentials_required",
    "sync_busy",
    "unexpected_error",
    "ok",
}
ERROR_TYPES = {
    "none",
    "provider",
    "timeout",
    "connection",
    "network",
    "tls",
    "authentication",
    "protocol",
    "response",
    "normalization",
    "storage",
    "request",
    "unexpected",
}


def classify(exc, stage):
    if isinstance(exc, ProviderError):
        reason = exc.reason_code if exc.reason_code in REASONS else "provider_error"
        kind = exc.error_type if exc.error_type in ERROR_TYPES else "provider"
        return kind, reason
    if isinstance(exc, imaplib.IMAP4.abort):
        # imaplib can wrap a socket send failure in abort. Inspect only the
        # bounded exception type chain, never its potentially sensitive text.
        nested = exc.__cause__ or exc.__context__
        seen = {id(exc)}
        for _ in range(5):
            if nested is None or id(nested) in seen:
                break
            seen.add(id(nested))
            if isinstance(nested, TimeoutError):
                return "timeout", "network_timeout"
            if isinstance(nested, ssl.SSLCertVerificationError):
                return "tls", "tls_verification_failed"
            if isinstance(nested, ssl.SSLError):
                return "tls", "tls_failed"
            nested = nested.__cause__ or nested.__context__
    if isinstance(exc, socket.gaierror):
        return "network", "dns_failed"
    if isinstance(exc, TimeoutError):
        return "timeout", "network_timeout"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "tls", "tls_verification_failed"
    if isinstance(exc, ssl.SSLError):
        return "tls", "tls_failed"
    if isinstance(exc, (imaplib.IMAP4.abort, ConnectionError, EOFError)):
        return "connection", "connection_lost"
    if isinstance(exc, imaplib.IMAP4.error):
        return (
            ("authentication", "authentication_failed")
            if stage == "authenticate"
            else ("protocol", "protocol_error")
        )
    if isinstance(exc, OSError):
        return "network", "network_io"
    if isinstance(exc, sqlite3.Error):
        return "storage", "cache_write_failed"
    if isinstance(exc, (UnicodeError, ValueError, TypeError, IndexError)):
        return (
            ("normalization", "normalization_failed")
            if stage == "normalize"
            else ("response", "invalid_response")
        )
    return "unexpected", "unexpected_error"


def metric(name, value=1):
    attempt = CURRENT.get()
    if attempt is not None and name in metrics.COUNTERS:
        attempt.metrics[name] += max(0, int(value))


def stage(name):
    attempt = CURRENT.get()
    if attempt is not None:
        attempt.stage = name if name in STAGES else "apply_snapshot"


def cleanup_failure(exc):
    attempt = CURRENT.get()
    if attempt:
        kind, reason = classify(exc, "cleanup")
        attempt.emit("sync_cleanup_error", "error", "cleanup", kind, reason)


class SyncAttempt:
    def __init__(self):
        self.id = uuid4().hex
        self.started = time.monotonic()
        self.stage = "lock"
        self.failure = None
        self.metrics = metrics.counters()

    def __enter__(self):
        self.context = CURRENT.set(self)
        return self

    def fail(self, kind, reason):
        self.failure = (
            kind if kind in ERROR_TYPES else "unexpected",
            reason if reason in REASONS else "unexpected_error",
        )

    def emit(self, event, outcome, operation_stage, kind, reason):
        record = {
            "event": event
            if event in {"sync_attempt", "sync_cleanup_error", "sync_state_error"}
            else "sync_attempt",
            "attempt_id": self.id,
            "outcome": outcome if outcome in {"success", "error"} else "error",
            "stage": operation_stage if operation_stage in STAGES else "apply_snapshot",
            "error_type": kind if kind in ERROR_TYPES else "unexpected",
            "reason_code": reason if reason in REASONS else "unexpected_error",
            "duration_ms": round(max(0, time.monotonic() - self.started) * 1000, 3),
        }
        # No exc_info, exception interpolation, arbitrary extras or remote text.
        LOGGER.log(
            logging.WARNING if outcome == "error" else logging.INFO, json.dumps(record, separators=(",", ":"))
        )

    def __exit__(self, exc_type, exc, tb):
        try:
            failure = self.failure or (classify(exc, self.stage) if exc else None)
            if failure:
                self.emit("sync_attempt", "error", self.stage, *failure)
            else:
                self.emit("sync_attempt", "success", "complete", "none", "ok")
        finally:
            metrics.emit("sync_metrics", self.id, (time.monotonic() - self.started) * 1000, self.metrics)
            CURRENT.reset(self.context)
        return False


def configure():
    """Dedicated JSON stderr output in the launcher; no file or remote sink."""
    if not LOGGER.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    if not metrics.LOGGER.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        metrics.LOGGER.addHandler(handler)
    metrics.LOGGER.setLevel(logging.INFO)
    metrics.LOGGER.propagate = False
