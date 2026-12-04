"""Single-message read-before-APPEND. Writes require an explicit capability."""

import re
import json
import logging
import time
from uuid import uuid4
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import BytesParser

from .diagnostics import LOGGER, classify
from .normalize import normalize
from .outbox import same_mail
from .provider import ImapAdapter
from .provider_config import YANDEX
from .metrics import emit as emit_metrics


class PersistenceError(Exception):
    def __init__(self, reason, uncertain=False, error_type="response"):
        super().__init__("Не удалось подтвердить сохранение копии в Sent.")
        self.reason, self.uncertain = reason, uncertain
        self.error_type = error_type


@dataclass
class SentEvidence:
    state: str
    reason: str
    folder: str | None = None
    uidvalidity: str | None = None
    uid: str | None = None
    messages: list = field(default_factory=list)


def header_values(message, key):
    return [
        value
        for name, values in message.get("headers", {}).items()
        if name.lower() == key.lower()
        for value in values
    ]


def equivalent(local, remote):
    if same_mail(local, remote):
        return True
    # A preserved independent origin marker plus semantic content/reply context
    # can identify MIME, Date or Message-ID rewriting. Not Subject alone.
    marker = header_values(local, "X-Email-Messenger-Send-ID")
    if not marker or marker != header_values(remote, "X-Email-Messenger-Send-ID"):
        return False
    adjusted = dict(remote, message_id=local["message_id"], date=local["date"])
    return same_mail(local, adjusted)


class ImapSentAdapter(ImapAdapter):
    def __init__(self, email, password, *, allow_append=False, profile=YANDEX, connection_factory=None):
        super().__init__(email, password, profile=profile, connection_factory=connection_factory)
        self.allow_append = allow_append

    @staticmethod
    def quote(value):
        if not isinstance(value, str) or any(c in value for c in "\r\n\x00"):
            raise PersistenceError("invalid_query")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _probe(self, stage):
        self._probe_stage = stage
        self._imap_status = "none"

    def process(self, local, wire, claim=None):
        self._started, self._attempt = time.monotonic(), uuid4().hex
        self._probe("connect")
        self._query_kind = "none"
        reason, kind, outcome = "ok", "none", "success"
        try:
            result = self._process(local, wire, claim)
            if result.state in {"failed", "uncertain"}:
                reason, kind, outcome = result.reason, "response", "error"
            return result
        except PersistenceError as exc:
            reason, kind, outcome = exc.reason, exc.error_type, "error"
            raise
        finally:
            self._emit("summary", outcome, kind, reason)
            emit_metrics(
                "sent_metrics", self._attempt, (time.monotonic() - self._started) * 1000, self.metrics
            )

    def _emit(self, phase, outcome, kind, reason):
        LOGGER.log(
            logging.WARNING if outcome == "error" else logging.INFO,
            json.dumps(
                {
                    "event": "sent_probe",
                    "phase": phase,
                    "attempt_id": self._attempt,
                    "stage": self._probe_stage,
                    "outcome": outcome,
                    "reason_code": reason,
                    "error_type": kind,
                    "imap_status": self._imap_status,
                    "query_kind": self._query_kind,
                    "duration_ms": round((time.monotonic() - self._started) * 1000, 3),
                },
                separators=(",", ":"),
            ),
        )

    def _search(self, client, query, kind):
        self._probe("sent_search")
        self._query_kind = kind
        try:
            if time.monotonic() - self._started > 30:
                raise PersistenceError("sent_probe_budget")
            status, found = self._call(client, "uid", "search", None, *query)
            self._status(status)
            if status == "NO":
                self._emit("step", "error", "protocol", "sent_search_failed")
                return None  # rejection is never an empty successful inventory
            if status != "OK":
                raise PersistenceError("sent_search_failed", error_type="protocol")
            if not isinstance(found, (list, tuple)) or len(found) != 1 or not isinstance(found[0], bytes):
                raise PersistenceError("sent_search_failed")
            uids = found[0].split()
            if any(not uid.isdigit() or int(uid) < 1 for uid in uids) or len(set(uids)) != len(uids):
                raise PersistenceError("sent_search_invalid")
            if len(uids) > 100:
                raise PersistenceError("sent_search_limit")  # no truncation, no absence proof
            self._emit("step", "success", "none", "ok")
            return set(uids)
        except PersistenceError as exc:
            self._emit("step", "error", exc.error_type, exc.reason)
            raise
        except Exception as exc:
            error_type, _ = classify(exc, "search")
            self._emit("step", "error", error_type, "sent_search_failed")
            raise

    def _inventory_candidates(self, client, local, marker, validity, folder):
        self._probe("sent_select")
        status, counts = self._call(client, "select", self.quote(folder), readonly=True)
        self._status(status)
        if status != "OK":
            raise PersistenceError("sent_select_failed", error_type="protocol")
        if (
            not isinstance(counts, (list, tuple))
            or len(counts) != 1
            or not isinstance(counts[0], bytes)
            or not counts[0].isdigit()
        ):
            raise PersistenceError("sent_inventory_incomplete")
        if int(counts[0]) > 100:
            raise PersistenceError("sent_search_limit")
        generation = client.response("UIDVALIDITY")[1]
        if generation != [validity.encode("ascii")]:
            raise PersistenceError("sent_inventory_incomplete")
        inventory = self._search(client, ["ALL"], "uid_inventory")
        if inventory is None:
            raise PersistenceError("sent_search_failed", error_type="protocol")
        candidates = set()
        for uid in sorted(inventory, key=int):
            if time.monotonic() - self._started > 30:
                raise PersistenceError("sent_inventory_incomplete")
            self._probe("sent_fetch")
            status, data = self._call(
                client,
                "uid",
                "fetch",
                uid.decode("ascii"),
                "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID X-EMAIL-MESSENGER-SEND-ID)])",
            )
            self._status(status)
            literals = [
                v
                for v in data or []
                if isinstance(v, tuple)
                and len(v) == 2
                and isinstance(v[0], bytes)
                and isinstance(v[1], bytes)
                and re.search(rb"\bUID\s+" + uid + rb"\b", v[0])
            ]
            if status != "OK" or len(literals) != 1 or len(literals[0][1]) > 65536:
                raise PersistenceError("sent_fetch_failed")
            headers = BytesParser(policy=policy.default).parsebytes(literals[0][1], headersonly=True)
            if headers.defects:
                raise PersistenceError("sent_inventory_incomplete")
            mids = headers.get_all("Message-ID", [])
            markers = headers.get_all("X-Email-Messenger-Send-ID", [])
            if any(getattr(value, "defects", ()) for value in [*mids, *markers]):
                raise PersistenceError("sent_inventory_incomplete")
            if any(str(value).strip() == local["message_id"] for value in mids) or (
                marker and any(str(value).strip() == marker[0] for value in markers)
            ):
                candidates.add(uid)
        # A changing inventory/generation is not a complete negative observation.
        self._probe("sent_select")
        status, _ = self._call(client, "select", self.quote(folder), readonly=True)
        self._status(status)
        if status != "OK":
            raise PersistenceError("sent_select_failed", error_type="protocol")
        # imaplib.response consumes its cached response. A fresh EXAMINE is
        # required before asking for UIDVALIDITY a second time.
        generation = client.response("UIDVALIDITY")[1]
        current = self._search(client, ["ALL"], "uid_inventory_verify")
        if (
            current is None
            or current != inventory
            or generation != [validity.encode("ascii")]
            or time.monotonic() - self._started > 30
        ):
            raise PersistenceError("sent_inventory_incomplete")
        return candidates

    def _candidates(self, client, local, marker, validity, folder):
        mid = ["HEADER", "Message-ID", self.quote(local["message_id"])]
        origin = ["HEADER", "X-Email-Messenger-Send-ID", self.quote(marker[0])] if marker else None
        initial = self._search(
            client, ["OR", *mid, *origin] if origin else mid, "header_or" if origin else "header_message_id"
        )
        if initial is not None:
            return initial
        if origin:
            by_id = self._search(client, mid, "header_message_id")
            by_marker = self._search(client, origin, "header_marker")
            if by_id is not None and by_marker is not None:
                union = by_id | by_marker
                if len(union) > 100:
                    raise PersistenceError("sent_search_limit")
                return union
        # A failed individual search cannot authorize APPEND. Only a complete,
        # bounded scan of the ENTIRE inventory can replace the failed searches.
        return self._inventory_candidates(client, local, marker, validity, folder)

    def _status(self, status):
        self._imap_status = status if status in {"OK", "NO", "BAD", "BYE"} else "invalid"

    def _process(self, local, wire, claim=None):
        client, append_started = None, False
        try:
            client = self._connect()
            self._probe("sent_folder_discovery")
            # Never write to a name-only guess, never CREATE a guessed folder.
            sent = [f for f in self._folders(client) if f.get("sent_source") == "special_use"]
            if not sent and b"SPECIAL-USE" in {
                c.upper() if isinstance(c, bytes) else c.upper().encode()
                for c in getattr(client, "capabilities", ())
            }:
                sent = [
                    f
                    for f in self._folders(client, special_use=True)
                    if f.get("sent_source") == "special_use"
                ]
            if len(sent) != 1:
                raise PersistenceError("sent_folder_unresolved")
            folder, validity = sent[0]["name"], None
            quoted = self.quote(folder)
            self._probe("sent_select")
            status, _ = self._call(client, "select", quoted, readonly=True)
            self._status(status)
            if status != "OK":
                raise PersistenceError("sent_select_failed", error_type="protocol")
            generation = client.response("UIDVALIDITY")[1]
            if (
                not generation
                or not isinstance(generation[0], bytes)
                or not generation[0].isdigit()
                or int(generation[0]) < 1
            ):
                raise PersistenceError("sent_uidvalidity_missing")
            validity = generation[0].decode("ascii")
            marker = header_values(local, "X-Email-Messenger-Send-ID")
            uids = self._candidates(client, local, marker, validity, folder)
            matches, conflicting = [], False
            for uid in sorted(uids, key=int):
                if time.monotonic() - self._started > 30:
                    raise PersistenceError("sent_probe_budget")
                self._probe("sent_fetch")
                uid = uid.decode("ascii")
                status, sizes = self._call(client, "uid", "fetch", uid, "(UID RFC822.SIZE)")
                self._status(status)
                size = re.search(
                    rb"RFC822.SIZE\s+(\d+)", b" ".join(v for v in sizes or [] if isinstance(v, bytes))
                )
                if status != "OK" or not size or int(size.group(1)) > 10 * 1024 * 1024:
                    raise PersistenceError("sent_fetch_failed")
                status, data = self._call(client, "uid", "fetch", uid, "(UID FLAGS INTERNALDATE BODY.PEEK[])")
                self._status(status)
                literals = [
                    v
                    for v in data or []
                    if isinstance(v, tuple)
                    and len(v) == 2
                    and isinstance(v[0], bytes)
                    and isinstance(v[1], bytes)
                    and re.search(rb"\bUID\s+" + uid.encode() + rb"\b", v[0])
                ]
                if status != "OK" or len(literals) != 1:
                    raise PersistenceError("sent_fetch_failed")
                flags = re.search(rb"FLAGS\s+\(([^)]*)\)", literals[0][0])
                remote = normalize(
                    literals[0][1],
                    self.email,
                    folder,
                    validity,
                    uid,
                    flags.group(1).decode("ascii", "replace").split() if flags else [],
                    "sent",
                    provider=self.profile.id,
                )
                data = remote.dump()
                if equivalent(local, data):
                    matches.append(remote)
                elif data.get("message_id") == local["message_id"] or (
                    marker and marker == header_values(data, "X-Email-Messenger-Send-ID")
                ):
                    conflicting = True
            if matches:
                return SentEvidence(
                    "persisted",
                    "sent_observed",
                    folder,
                    validity,
                    matches[0].uid if len(matches) == 1 else None,
                    matches,
                )
            if conflicting:
                self._probe("sent_candidate_ambiguous")
                return SentEvidence("uncertain", "sent_candidate_mismatch", folder, validity)
            if time.monotonic() - self._started > 30:
                raise PersistenceError("sent_probe_budget")
            if claim is None:
                return SentEvidence("pending", "sent_not_found", folder, validity)
            if not self.allow_append:
                raise PersistenceError("append_disabled")
            original_date = datetime.fromisoformat(local["date"])
            if not claim():
                return SentEvidence("pending", "append_not_claimed", folder, validity)
            self._probe("sent_append")
            append_started = True
            # Original MIME, including all original threading headers. APPEND is
            # mailbox insertion, never SMTP and never a resend to recipients.
            status, response = self._call(client, "append", quoted, "(\\Seen)", original_date, wire)
            self._status(status)
            if status in ("NO", "BAD"):
                return SentEvidence("failed", "append_rejected", folder, validity)
            if status != "OK":
                return SentEvidence("uncertain", "append_result_unknown", folder, validity)
            # APPENDUID is optional. Tagged OK itself confirms persistence.
            try:
                ack = client.response("APPENDUID")[1]
                ack_raw = b" ".join(v for v in ack or [] if isinstance(v, bytes))
            except Exception:
                ack_raw = b""  # tagged OK is already a positive persistence ack
            matched = re.fullmatch(rb"(\d+)\s+(\d+)", ack_raw)
            if matched and all(int(v) > 0 for v in matched.groups()):
                return SentEvidence(
                    "persisted",
                    "append_confirmed",
                    folder,
                    matched.group(1).decode(),
                    matched.group(2).decode(),
                )
            return SentEvidence("persisted", "append_confirmed", folder)
        except PersistenceError:
            raise
        except Exception as exc:
            stage = self._probe_stage
            if stage == "connect":
                stage = "authenticate" if self._operation_stage == "authenticate" else "connect"
                self._probe(stage)
            failures = {
                "connect": "connect_failed",
                "authenticate": "authenticate_failed",
                "sent_folder_discovery": "sent_folder_discovery_failed",
                "sent_select": "sent_select_failed",
                "sent_search": "sent_search_failed",
                "sent_fetch": "sent_fetch_failed",
            }
            kind, _ = classify(exc, self._operation_stage if stage == "authenticate" else stage)
            # Never parse/log a potentially sensitive remote exception message.
            raise PersistenceError(
                "append_result_unknown" if append_started else failures.get(stage, "sent_probe_failed"),
                append_started,
                error_type=kind,
            ) from None
        finally:
            if client is not None:
                self._close(client)


YandexSentAdapter = ImapSentAdapter  # compatibility alias
