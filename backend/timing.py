"""Bounded numeric monotonic telemetry. No resource identifiers, URLs or mail fields."""

from contextvars import ContextVar
from contextlib import contextmanager
from functools import wraps
from time import perf_counter
import json
import logging

CURRENT = ContextVar("safe_timing", default=None)
PHASES = frozenset(
    {
        "request",
        "auth",
        "policy",
        "workspace",
        "dns",
        "tcp",
        "tls",
        "imap_auth",
        "folders",
        "search",
        "fetch",
        "mime",
        "sqlite",
        "core",
        "queue",
    }
)


@contextmanager
def span(phase):
    started = perf_counter()
    try:
        yield
    finally:
        values = CURRENT.get()
        if values is not None and phase in PHASES:
            entry = values.setdefault(phase, [0.0, 0])
            entry[0] += (perf_counter() - started) * 1000
            entry[1] += 1


def timed(phase):
    def decorate(function):
        @wraps(function)
        def measured(*args, **kwargs):
            with span(phase):
                return function(*args, **kwargs)

        return measured

    return decorate


def header(values):
    return ", ".join(
        f"{key};dur={max(0, value[0]):.3f}" for key, value in sorted(values.items()) if key in PHASES
    )


def emit(values):
    logging.getLogger("email_messenger.metrics").info(
        json.dumps(
            {
                "event": "request_timing",
                "phases": {
                    k: {"ms": round(max(0, v[0]), 3), "calls": v[1]} for k, v in values.items() if k in PHASES
                },
            },
            separators=(",", ":"),
        )
    )
