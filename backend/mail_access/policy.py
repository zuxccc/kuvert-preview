"""Control-plane ownership/grants/vault. No user-supplied filesystem paths."""

from ..timing import timed

from contextlib import contextmanager
from dataclasses import dataclass
import json
import time
from uuid import UUID, uuid4

from cryptography.fernet import InvalidToken

from ..auth.control import WorkspaceBinding
from ..auth.oidc import AuthFailure

PURPOSES = frozenset(
    {
        "interactive_read",
        "mail_send",
        "sent_persistence",
        "background_detection",
        "push_notifications",
        "settings_sync",
        "draft_sync",
    }
)


@dataclass(frozen=True)
class Lease:
    user_id: str
    session_id: str
    account_id: str
    workspace_id: str
    epochs: tuple


class MailPolicy:
    def __init__(self, control):
        self.control = control
        with control.lock, control.db:
            control.db.executescript("""
                CREATE TABLE IF NOT EXISTS mail_workspaces (
                    id TEXT PRIMARY KEY,user_id TEXT NOT NULL UNIQUE REFERENCES users(id));
                CREATE TABLE IF NOT EXISTS connected_accounts (
                    id TEXT PRIMARY KEY,user_id TEXT NOT NULL REFERENCES users(id),
                    workspace_id TEXT NOT NULL REFERENCES mail_workspaces(id),
                    provider TEXT NOT NULL,email TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(user_id,email));
                CREATE TABLE IF NOT EXISTS mail_permissions (
                    user_id TEXT NOT NULL,account_id TEXT NOT NULL REFERENCES connected_accounts(id),
                    purpose TEXT NOT NULL,enabled INTEGER NOT NULL,epoch INTEGER NOT NULL,
                    updated INTEGER NOT NULL,reason TEXT NOT NULL,
                    PRIMARY KEY(user_id,account_id,purpose));
                CREATE TABLE IF NOT EXISTS mail_credentials (
                    user_id TEXT NOT NULL,account_id TEXT NOT NULL REFERENCES connected_accounts(id),
                    sealed TEXT NOT NULL,PRIMARY KEY(user_id,account_id));
                CREATE TABLE IF NOT EXISTS mail_jobs (
                    id TEXT PRIMARY KEY,user_id TEXT NOT NULL,account_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,epochs TEXT NOT NULL,state TEXT NOT NULL,
                    reason TEXT NOT NULL,created INTEGER NOT NULL);
            """)

    def session(self, user, session):
        c = self.control
        row = c.db.execute(
            """SELECT s.id FROM sessions s JOIN users u ON u.id=s.user_id
                             JOIN devices d ON d.id=s.device_id AND d.user_id=s.user_id
                             WHERE s.id=? AND s.user_id=? AND s.revoked=0 AND d.revoked=0
                             AND u.status='active' AND s.assurance='mfa' AND s.epoch=u.epoch AND s.expires>?""",
            (session, user, time.time()),
        ).fetchone()
        if not row:
            raise AuthFailure("session_expired")

    @timed("policy")
    def workspace(self, principal):
        c = self.control
        with c.lock, c.db:
            self.session(principal.user_id, principal.session_id)
            c.db.execute(
                "INSERT OR IGNORE INTO mail_workspaces VALUES(?,?)", (str(uuid4()), principal.user_id)
            )
            row = c.db.execute(
                "SELECT id FROM mail_workspaces WHERE user_id=?", (principal.user_id,)
            ).fetchone()
            return str(UUID(row[0]))

    @timed("policy")
    def owned(self, principal, account, enabled=True):
        c = self.control
        with c.lock:
            self.session(principal.user_id, principal.session_id)
            row = c.db.execute(
                "SELECT * FROM connected_accounts WHERE id=? AND user_id=?", (account, principal.user_id)
            ).fetchone()
            if row is None:
                raise AuthFailure("resource_not_found", 404)
            if enabled and not row["enabled"]:
                raise AuthFailure("connection_revoked", 403)
            return dict(row)

    def listing(self, principal):
        with self.control.lock:
            self.session(principal.user_id, principal.session_id)
            return [
                dict(r)
                for r in self.control.db.execute(
                    "SELECT id,provider,email,enabled,workspace_id FROM connected_accounts WHERE user_id=? ORDER BY id",
                    (principal.user_id,),
                )
            ]

    @timed("policy")
    def resolve(self, principal, connection_id):
        row = self.owned(principal, connection_id)
        return WorkspaceBinding(principal.user_id, connection_id, str(UUID(row["workspace_id"])))

    def bind(self, principal, workspace, account, provider, email, password):
        c = self.control
        with c.lock, c.db:
            self.session(principal.user_id, principal.session_id)
            if not c.db.execute(
                "SELECT 1 FROM mail_workspaces WHERE id=? AND user_id=?", (workspace, principal.user_id)
            ).fetchone():
                raise AuthFailure("resource_not_found", 404)
            c.db.execute(
                "INSERT INTO connected_accounts VALUES(?,?,?,?,?,1)",
                (account, principal.user_id, workspace, provider, email),
            )
            for purpose in sorted(PURPOSES):
                c.db.execute(
                    "INSERT INTO mail_permissions VALUES(?,?,?,?,?,?,?)",
                    (principal.user_id, account, purpose, 0, 0, int(time.time()), "default_disabled"),
                )
            self.put_secret(principal, account, password)

    def permissions(self, principal, account):
        with self.control.lock:
            self.owned(principal, account, enabled=False)
            return [
                dict(r)
                for r in self.control.db.execute(
                    "SELECT purpose,enabled,epoch,updated,reason FROM mail_permissions WHERE user_id=? AND account_id=? ORDER BY purpose",
                    (principal.user_id, account),
                )
            ]

    def change(self, principal, account, purpose, enabled, expected):
        if purpose not in PURPOSES:
            raise AuthFailure("unknown_purpose", 422)
        c = self.control
        with c.lock, c.db:
            self.owned(principal, account)
            updated = c.db.execute(
                """UPDATE mail_permissions SET enabled=?,epoch=epoch+1,updated=?,reason='user_request'
                                     WHERE user_id=? AND account_id=? AND purpose=? AND epoch=?""",
                (int(enabled), int(time.time()), principal.user_id, account, purpose, expected),
            )
            if updated.rowcount != 1:
                raise AuthFailure("permission_conflict", 409)
        return self.permissions(principal, account)

    def change_bundle(self, principal, account, desired, expected):
        allowed = {"interactive_read", "mail_send", "sent_persistence"}
        if (
            not desired
            or set(desired) != set(expected)
            or not set(desired) <= allowed
            or any(type(v) is not bool for v in desired.values())
        ):
            raise AuthFailure("invalid_permission_bundle", 422)
        c = self.control
        with c.lock, c.db:
            self.owned(principal, account)
            rows = {
                r["purpose"]: r
                for r in c.db.execute(
                    "SELECT purpose,epoch FROM mail_permissions WHERE user_id=? AND account_id=?",
                    (principal.user_id, account),
                )
            }
            if any(
                k not in rows or type(expected[k]) is not int or expected[k] != rows[k]["epoch"]
                for k in desired
            ):
                raise AuthFailure("permission_conflict", 409)
            for k, v in desired.items():
                c.db.execute(
                    "UPDATE mail_permissions SET enabled=?,epoch=epoch+1,updated=?,reason='user_bundle' WHERE user_id=? AND account_id=? AND purpose=?",
                    (int(v), int(time.time()), principal.user_id, account, k),
                )
        return self.permissions(principal, account)

    @timed("policy")
    def lease(self, principal, account, purposes):
        c = self.control
        with c.lock:
            binding = self.resolve(principal, account)
            epochs = []
            for purpose in sorted(set(purposes)):
                grant = c.db.execute(
                    "SELECT enabled,epoch FROM mail_permissions WHERE user_id=? AND account_id=? AND purpose=?",
                    (principal.user_id, account, purpose),
                ).fetchone()
                if grant is None or not grant["enabled"]:
                    raise AuthFailure("permission_denied", 403)
                epochs.append((purpose, grant["epoch"]))
            return Lease(
                principal.user_id,
                principal.session_id,
                account,
                binding.workspace_id,
                tuple(epochs),
            )

    @contextmanager
    def guard(self, lease):
        c = self.control
        with c.lock:
            self.session(lease.user_id, lease.session_id)
            row = c.db.execute(
                "SELECT enabled,workspace_id FROM connected_accounts WHERE id=? AND user_id=?",
                (lease.account_id, lease.user_id),
            ).fetchone()
            if row is None or not row["enabled"] or row["workspace_id"] != lease.workspace_id:
                raise AuthFailure("connection_revoked", 403)
            for purpose, epoch in lease.epochs:
                row = c.db.execute(
                    "SELECT enabled,epoch FROM mail_permissions WHERE user_id=? AND account_id=? AND purpose=?",
                    (lease.user_id, lease.account_id, purpose),
                ).fetchone()
                if row is None or not row["enabled"] or row["epoch"] != epoch:
                    raise AuthFailure("permission_revoked", 403)
            yield

    def put_secret(self, principal, account, password):
        c = self.control
        with c.lock, c.db:
            self.owned(principal, account)
            replacing = c.db.execute(
                "SELECT 1 FROM mail_credentials WHERE user_id=? AND account_id=?",
                (principal.user_id, account),
            ).fetchone()
            sealed = c.seal({"user": principal.user_id, "account": account, "password": password})
            c.db.execute(
                "INSERT OR REPLACE INTO mail_credentials VALUES(?,?,?)", (principal.user_id, account, sealed)
            )
            if replacing:
                # Old jobs must never silently inherit a newly supplied credential.
                c.db.execute(
                    "UPDATE mail_permissions SET epoch=epoch+1,updated=?,reason='credential_rotation' WHERE user_id=? AND account_id=?",
                    (int(time.time()), principal.user_id, account),
                )

    def secret(self, lease):
        c = self.control
        with self.guard(lease):
            row = c.db.execute(
                "SELECT sealed FROM mail_credentials WHERE user_id=? AND account_id=?",
                (lease.user_id, lease.account_id),
            ).fetchone()
            if row is None:
                raise AuthFailure("mail_credentials_required", 409)
            try:
                value = c.unseal(row[0])
                if value["user"] != lease.user_id or value["account"] != lease.account_id:
                    raise ValueError()
                if not isinstance(value["password"], str) or not 0 < len(value["password"]) <= 1024:
                    raise ValueError()
                return value["password"]
            except (InvalidToken, ValueError, KeyError, TypeError):
                raise AuthFailure("credential_unavailable", 503) from None

    def disconnect(self, principal, account, credentials_only=False):
        c = self.control
        with c.lock, c.db:
            self.owned(principal, account, enabled=False)
            c.db.execute(
                "DELETE FROM mail_credentials WHERE user_id=? AND account_id=?", (principal.user_id, account)
            )
            c.db.execute(
                "UPDATE mail_permissions SET enabled=0,epoch=epoch+1,updated=?,reason='revoked' WHERE user_id=? AND account_id=?",
                (int(time.time()), principal.user_id, account),
            )
            if not credentials_only:
                c.db.execute(
                    "UPDATE connected_accounts SET enabled=0 WHERE user_id=? AND id=?",
                    (principal.user_id, account),
                )
            c.db.execute(
                "UPDATE mail_jobs SET state='blocked',reason='revoked' WHERE user_id=? AND account_id=? AND state='pending'",
                (principal.user_id, account),
            )

    def enqueue(self, lease):
        with self.guard(lease), self.control.db:
            job = str(uuid4())
            self.control.db.execute(
                "INSERT INTO mail_jobs VALUES(?,?,?,?,?,?,?,?)",
                (
                    job,
                    lease.user_id,
                    lease.account_id,
                    lease.session_id,
                    json.dumps(lease.epochs),
                    "pending",
                    "queued",
                    int(time.time()),
                ),
            )
            return job
