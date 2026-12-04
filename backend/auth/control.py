"""Separate identity store. No mail workspace or credential migrations."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Protocol
from uuid import uuid4

from cryptography.fernet import Fernet


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class PrincipalContext:
    user_id: str
    session_id: str
    device_id: str
    auth_time: int
    assurance: str
    session_state: str
    credential_generation: int = 0


@dataclass(frozen=True)
class WorkspaceBinding:
    user_id: str
    connection_id: str
    workspace_id: str


class WorkspaceResolver(Protocol):
    """N1.2 seam only. No client-supplied user_id is authoritative."""

    def resolve(self, principal: PrincipalContext, connection_id: str) -> WorkspaceBinding: ...


class ControlStore:
    def __init__(self, path: Path, encryption_key: bytes):
        path = Path(path)
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.cipher = Fernet(encryption_key)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL,
                status TEXT NOT NULL, created INTEGER NOT NULL, epoch INTEGER NOT NULL DEFAULT 0,
                UNIQUE(issuer,subject));
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
                created INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE,
                user_id TEXT NOT NULL REFERENCES users(id), device_id TEXT NOT NULL REFERENCES devices(id),
                epoch INTEGER NOT NULL, auth_time INTEGER NOT NULL, assurance TEXT NOT NULL,
                oidc_sid TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0, sealed TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS login_transactions (
                state_hash TEXT PRIMARY KEY, binding_hash TEXT NOT NULL,
                expires INTEGER NOT NULL, sealed TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS user_sessions ON sessions(user_id,revoked);
        """)
        path.chmod(0o600)
        self.expire()
        self.next_cleanup = time.monotonic() + 60

    def expire(self):
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='session_lifecycle'").fetchone():
                self.db.execute(
                    """UPDATE sessions SET revoked=1,sealed='' WHERE revoked=0 AND
                    ((id NOT IN (SELECT id FROM session_lifecycle) AND expires<=?) OR id IN
                    (SELECT id FROM session_lifecycle WHERE deadline<=? OR (remembered=0 AND sessions.expires<=?)))""",
                    (int(time.time()),) * 3,
                )
            else:
                self.db.execute(
                    "UPDATE sessions SET revoked=1,sealed='' WHERE expires<=? AND revoked=0",
                    (int(time.time()),),
                )
            self.clear_revoked_credentials()

    def clear_revoked_credentials(self):
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='session_lifecycle'").fetchone():
            self.db.execute("""UPDATE session_lifecycle SET successor=NULL,previous_hash=NULL,
                previous_until=NULL,mutation=NULL,refreshing=0 WHERE id IN (SELECT id FROM sessions WHERE revoked=1)""")

    def seal(self, value):
        return self.cipher.encrypt(json.dumps(value).encode()).decode()

    def unseal(self, value):
        return json.loads(self.cipher.decrypt(value.encode()))

    def begin(
        self,
        state,
        binding,
        nonce,
        verifier,
        now=None,
        remember=None,
        previous_session=None,
        registration=False,
        new_device=False,
    ):
        now = int(time.time()) if now is None else now
        with self.lock, self.db:
            self.db.execute("DELETE FROM login_transactions WHERE expires<=?", (now,))
            self.db.execute(
                "INSERT INTO login_transactions VALUES(?,?,?,?)",
                (
                    digest(state),
                    digest(binding),
                    now + 300,
                    self.seal(
                        {
                            "nonce": nonce,
                            "verifier": verifier,
                            **({"registration": True} if registration else {}),
                            **({"new_device": True} if new_device else {}),
                            **(
                                {
                                    "remember": remember,
                                    "started_at": now,
                                    "previous_session": previous_session,
                                }
                                if remember is not None
                                else {}
                            ),
                        }
                    ),
                ),
            )

    def consume(self, state, binding, now=None):
        now = int(time.time()) if now is None else now
        with self.lock, self.db:
            # Atomic single-use consume, including across independent SQLite connections.
            row = self.db.execute(
                "DELETE FROM login_transactions WHERE state_hash=? AND binding_hash=? AND expires>? RETURNING sealed",
                (digest(state), digest(binding), now),
            ).fetchone()
            return self.unseal(row["sealed"]) if row else None

    def issue(self, claims, tokens, ttl, previous_token=None, trusted_device_id=None):
        now = int(time.time())
        raw, csrf, session, device = (
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(32),
            str(uuid4()),
            str(uuid4()),
        )
        # No renewal: both IdP access lifetime and configured BFF lifetime cap access.
        expires = min(now + ttl, int(claims["exp"]), now + int(tokens["expires_in"]))
        if expires <= now:
            raise ValueError("expired token")
        with self.lock, self.db:
            user = self.db.execute(
                "SELECT * FROM users WHERE issuer=? AND subject=?", (claims["iss"], claims["sub"])
            ).fetchone()
            if user is None:
                self.db.execute(
                    "INSERT INTO users VALUES(?,?,?,?,?,0)",
                    (str(uuid4()), claims["iss"], claims["sub"], "active", now),
                )
                user = self.db.execute(
                    "SELECT * FROM users WHERE issuer=? AND subject=?", (claims["iss"], claims["sub"])
                ).fetchone()
            if user["status"] != "active":
                raise ValueError("profile disabled")
            if previous_token:
                self.db.execute(
                    "UPDATE sessions SET revoked=1,sealed='' WHERE token_hash=?", (digest(previous_token),)
                )
            if trusted_device_id:
                registered = self.db.execute(
                    "SELECT id FROM devices WHERE id=? AND user_id=? AND revoked=0",
                    (trusted_device_id, user["id"]),
                ).fetchone()
                if not registered:
                    raise ValueError("device revoked")
                device = trusted_device_id
            else:
                self.db.execute("INSERT INTO devices VALUES(?,?,?,0)", (device, user["id"], now))
            self.db.execute(
                "INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session,
                    digest(raw),
                    user["id"],
                    device,
                    user["epoch"],
                    claims["auth_time"],
                    claims["acr"],
                    claims["sid"],
                    now,
                    expires,
                    0,
                    self.seal(
                        {
                            "access_token": tokens["access_token"],
                            "refresh_token": tokens.get("refresh_token"),
                            "csrf": csrf,
                        }
                    ),
                ),
            )
        return raw

    def lookup(self, raw):
        if not raw or len(raw) > 256:
            return None
        with self.lock:
            if time.monotonic() >= self.next_cleanup:
                self.expire()
                self.next_cleanup = time.monotonic() + 60
        with self.lock:
            row = self.db.execute(
                """SELECT s.*, u.status AS profile_status,u.created AS user_created,
                                  u.epoch AS current_epoch,u.subject AS subject,u.issuer AS issuer,d.revoked AS device_revoked
                                  FROM sessions s JOIN users u ON u.id=s.user_id
                                  JOIN devices d ON d.id=s.device_id WHERE token_hash=?""",
                (digest(raw),),
            ).fetchone()
            if (
                row is None
                or row["revoked"]
                or row["device_revoked"]
                or row["profile_status"] != "active"
                or row["epoch"] != row["current_epoch"]
                or row["expires"] <= time.time()
            ):
                return None
            return dict(row)

    def revoke(self, session_id):
        with self.lock, self.db:
            self.db.execute("UPDATE sessions SET revoked=1,sealed='' WHERE id=?", (session_id,))
            self.clear_revoked_credentials()

    def revoke_user(self, user_id):
        with self.lock, self.db:
            self.db.execute("UPDATE users SET epoch=epoch+1 WHERE id=?", (user_id,))
            self.db.execute("UPDATE sessions SET revoked=1,sealed='' WHERE user_id=?", (user_id,))
            self.clear_revoked_credentials()

    def revoke_device(self, user_id, device_id):
        with self.lock, self.db:
            self.db.execute("UPDATE devices SET revoked=1 WHERE id=? AND user_id=?", (device_id, user_id))
            self.db.execute(
                "UPDATE sessions SET revoked=1,sealed='' WHERE device_id=? AND user_id=?",
                (device_id, user_id),
            )
            self.clear_revoked_credentials()

    def close(self):
        self.db.close()
