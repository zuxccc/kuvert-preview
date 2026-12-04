"""Online IdP-backed session families; no browser tokens and no offline access."""

import asyncio
import secrets
import time
from weakref import WeakValueDictionary
from uuid import UUID

from .control import digest
from .oidc import AuthFailure


class Lifecycle:
    def __init__(self, store, config, identity):
        self.store, self.config, self.identity = store, config, identity
        self.locks = WeakValueDictionary()  # in-flight locks only; single-process BFF ownership required
        with store.lock, store.db:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS session_lifecycle (
                    id TEXT PRIMARY KEY REFERENCES sessions(id), remembered INTEGER NOT NULL,
                    deadline INTEGER NOT NULL, credential_deadline INTEGER NOT NULL,
                    access_deadline INTEGER NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
                    previous_hash TEXT, previous_until INTEGER, mutation TEXT,
                    successor TEXT, refreshing INTEGER NOT NULL DEFAULT 0);
            """)
            # A consumed refresh token cannot be retried after a process crash.
            store.db.execute(
                "UPDATE sessions SET revoked=1,sealed='' WHERE id IN (SELECT id FROM session_lifecycle WHERE refreshing=1)"
            )
            store.clear_revoked_credentials()

    def state(self, session):
        with self.store.lock:
            row = self.store.db.execute("SELECT * FROM session_lifecycle WHERE id=?", (session,)).fetchone()
            return dict(row) if row else None

    def attach(self, raw, claims, tokens, remember, nonce):
        s, c, now = self.store, self.config, int(time.time())
        row = s.lookup(raw)
        if not row or not tokens.get("refresh_token") or not tokens.get("refresh_expires_in", 0) > 0:
            raise AuthFailure("refresh_unavailable")
        deadline = min(
            now + (c.remember_ttl if remember else c.online_max), claims["auth_time"] + c.remember_ttl
        )
        with s.lock, s.db:
            payload = s.unseal(row["sealed"])
            payload["nonce"] = nonce
            s.db.execute(
                "INSERT INTO session_lifecycle(id,remembered,deadline,credential_deadline,access_deadline) VALUES(?,?,?,?,?)",
                (
                    row["id"],
                    int(remember),
                    deadline,
                    min(now + c.session_ttl, deadline, int(claims["exp"]), now + int(tokens["expires_in"])),
                    min(int(claims["exp"]), now + int(tokens["expires_in"])),
                ),
            )
            s.db.execute(
                "UPDATE sessions SET expires=?,sealed=? WHERE id=?",
                (min(now + c.idle_ttl, deadline), s.seal(payload), row["id"]),
            )

    def find(self, raw, previous=False):
        if not raw or len(raw) > 256:
            raise AuthFailure("session_expired")
        s = self.store
        with s.lock:
            row = s.db.execute(
                """SELECT s.*,u.issuer,u.subject,u.status AS profile_status,u.epoch AS current_epoch,
                d.revoked AS device_revoked,l.remembered,l.deadline,l.credential_deadline,l.access_deadline,
                l.generation,l.previous_hash,l.previous_until,l.mutation,l.successor,l.refreshing
                FROM sessions s JOIN users u ON u.id=s.user_id JOIN devices d ON d.id=s.device_id
                JOIN session_lifecycle l ON l.id=s.id WHERE s.token_hash=? OR (? AND l.previous_hash=?)""",
                (digest(raw), int(previous), digest(raw)),
            ).fetchone()
            if (
                not row
                or row["revoked"]
                or row["device_revoked"]
                or row["profile_status"] != "active"
                or row["epoch"] != row["current_epoch"]
                or row["deadline"] <= time.time()
                or row["issuer"] != self.config.issuer
            ):
                raise AuthFailure("session_expired")
            return dict(row)

    def admission(self, raw):
        row = self.find(raw, previous=True)
        if row["token_hash"] != digest(raw) and row["previous_until"] <= time.time():
            raise AuthFailure("session_expired")
        if row["expires"] <= time.time() and not row["remembered"]:
            raise AuthFailure("session_expired")
        return row, self.store.unseal(row["sealed"])

    async def renew(self, raw, supplied_csrf, expected, mutation, activity):
        try:
            UUID(mutation)
        except (ValueError, TypeError, AttributeError):
            raise AuthFailure("invalid_renewal", 422) from None
        row, payload = self.admission(raw)
        if expected != row["id"] or not secrets.compare_digest(supplied_csrf, payload["csrf"]):
            raise AuthFailure("csrf_failed", 403)
        lock = self.locks.setdefault(row["id"], asyncio.Lock())
        async with lock:
            row, payload = self.admission(raw)
            now = int(time.time())
            s = self.store
            c = self.config
            if row["token_hash"] != digest(raw):
                if row["mutation"] != mutation or row["previous_until"] <= now:
                    raise AuthFailure("credential_rotated", 409)
                # Same lost-ACK mutation only; live IdP validation still required.
                await self.identity.active(payload["access_token"], row["subject"], row["oidc_sid"])
                self.find(raw, previous=True)
                return s.unseal(row["successor"])["raw"], row
            if row["mutation"] == mutation:
                await self.identity.active(payload["access_token"], row["subject"], row["oidc_sid"])
                self.find(raw)
                return raw, row
            if row["access_deadline"] <= now + 30:
                with s.lock, s.db:
                    changed = s.db.execute(
                        "UPDATE session_lifecycle SET refreshing=1 WHERE id=? AND refreshing=0", (row["id"],)
                    ).rowcount
                if not changed:
                    raise AuthFailure("renewal_in_progress", 409)
                try:
                    claims, tokens = await self.identity.refresh(payload["refresh_token"], payload["nonce"])
                    if (
                        claims["sub"] != row["subject"]
                        or claims["sid"] != row["oidc_sid"]
                        or claims["auth_time"] != row["auth_time"]
                    ):
                        raise AuthFailure()
                    await self.identity.active(tokens["access_token"], row["subject"], row["oidc_sid"])
                    payload.update(access_token=tokens["access_token"], refresh_token=tokens["refresh_token"])
                    access_deadline = min(int(claims["exp"]), now + int(tokens["expires_in"]))
                except BaseException:
                    s.revoke(row["id"])  # unknown refresh consumption: never retry old refresh token
                    raise
            else:
                await self.identity.active(payload["access_token"], row["subject"], row["oidc_sid"])
                access_deadline = row["access_deadline"]
            successor = secrets.token_urlsafe(32)
            with s.lock, s.db:
                self.find(raw)  # logout/device/admin epoch may have changed during IdP I/O
                idle = min(now + c.idle_ttl, row["deadline"]) if activity else row["expires"]
                if idle <= now:
                    raise AuthFailure("session_expired")
                changed = s.db.execute(
                    "UPDATE sessions SET token_hash=?,expires=?,sealed=? WHERE id=? AND token_hash=? AND revoked=0",
                    (digest(successor), idle, s.seal(payload), row["id"], digest(raw)),
                ).rowcount
                if not changed:
                    raise AuthFailure("credential_rotated", 409)
                s.db.execute(
                    """UPDATE session_lifecycle SET previous_hash=?,previous_until=?,mutation=?,successor=?,
                    generation=generation+1,credential_deadline=?,access_deadline=?,refreshing=0 WHERE id=?""",
                    (
                        digest(raw),
                        now + 15,
                        mutation,
                        s.seal({"raw": successor}),
                        min(now + c.session_ttl, row["deadline"], access_deadline),
                        access_deadline,
                        row["id"],
                    ),
                )
            return successor, self.find(successor)
