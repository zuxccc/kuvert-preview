"""Content-free numeric telemetry, separate from sync error-event contracts."""

import json
import logging
from uuid import uuid4

LOGGER = logging.getLogger("email_messenger.metrics")
COUNTERS = (
    "connection_count",
    "imap_command_count",
    "body_bytes_downloaded",
    "header_bytes_downloaded",
    "cache_hits",
    "known_cached_uids",
)


def counters():
    return dict.fromkeys(COUNTERS, 0)


def emit(event, attempt_id, duration_ms=0, values=None, queue_wait_upper_bound_ms=None):
    record = {
        "event": event if event in {"sync_metrics", "sent_metrics", "queue_metrics"} else "sync_metrics",
        "attempt_id": attempt_id,
        "duration_ms": round(max(0, duration_ms), 3),
    }
    if values is not None:
        record["counters"] = {key: max(0, int(values.get(key, 0))) for key in COUNTERS}
    if queue_wait_upper_bound_ms is not None:
        record["queue_wait_upper_bound_ms"] = round(max(0, queue_wait_upper_bound_ms), 3)
        record["queue_wait_basis"] = "reservation_age_includes_smtp"
    LOGGER.info(json.dumps(record, separators=(",", ":")))


def queue_wait(created):
    from datetime import datetime, timezone

    try:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(created)).total_seconds() * 1000
    except (ValueError, TypeError):
        return
    emit("queue_metrics", uuid4().hex, queue_wait_upper_bound_ms=elapsed)
