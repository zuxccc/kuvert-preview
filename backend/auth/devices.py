"""Owner-scoped device registry and replay protection. No mailbox content/credentials."""

import json
import secrets
import time
from uuid import uuid4

from authlib.jose import JsonWebKey, JsonWebToken

from .control import digest
from .oidc import AuthFailure


class Devices:
    LIMIT = 4

    def __init__(self, store):
        self.store = store
        with store.lock, store.db:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS device_registrations (
                    id TEXT PRIMARY KEY REFERENCES devices(id), user_id TEXT NOT NULL REFERENCES users(id),
                    binding TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('web','desktop')),
                    label TEXT NOT NULL, public_key TEXT, slot INTEGER CHECK(slot IS NULL OR slot BETWEEN 0 AND 3),
                    last_activity INTEGER NOT NULL, UNIQUE(user_id,binding), UNIQUE(user_id,slot));
                CREATE TABLE IF NOT EXISTS native_challenges (
                    nonce_hash TEXT PRIMARY KEY, binding TEXT NOT NULL, expires INTEGER NOT NULL, created INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS native_device_sessions (
                    id TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(id),
                    user_id TEXT NOT NULL REFERENCES users(id), oidc_sid TEXT NOT NULL,
                    epoch INTEGER NOT NULL, auth_time INTEGER NOT NULL, expires INTEGER NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0, UNIQUE(device_id,oidc_sid));
                CREATE TABLE IF NOT EXISTS device_proof_replay (
                    jti_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS profile_names (user_id TEXT PRIMARY KEY REFERENCES users(id), label TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS profile_mail_metadata (
                    id TEXT PRIMARY KEY,user_id TEXT NOT NULL REFERENCES users(id), provider TEXT NOT NULL,
                    email TEXT NOT NULL, UNIQUE(user_id,provider,email));
            """)
            # Additive rollout closes all old unbound Web admissions; identity/mail rows survive.
            store.db.execute(
                "UPDATE sessions SET revoked=1,sealed='' WHERE device_id NOT IN (SELECT id FROM device_registrations)"
            )
            store.clear_revoked_credentials()

    def challenge(self, binding):
        now, nonce = int(time.time()), secrets.token_urlsafe(32)
        with self.store.lock, self.store.db:
            self.store.db.execute("DELETE FROM native_challenges WHERE expires<=?", (now,))
            count = self.store.db.execute("SELECT count(*) FROM native_challenges").fetchone()[0]
            if count >= 500:
                raise AuthFailure("registration_busy", 429)
            self.store.db.execute(
                "INSERT INTO native_challenges VALUES(?,?,?,?)", (digest(nonce), binding, now + 300, now)
            )
        return nonce

    def register(self, claims, binding, kind, label, public_key=None, nonce=None):
        s, now = self.store, int(time.time())
        if (
            kind not in {"web", "desktop"}
            or not isinstance(label, str)
            or not 1 <= len(label.strip()) <= 80
            or any(ord(c) < 32 for c in label)
        ):
            raise AuthFailure("invalid_device", 422)
        with s.lock, s.db:
            # First statement is a write: SQLite serializes quota allocation across connections.
            s.db.execute(
                "INSERT OR IGNORE INTO users VALUES(?,?,?,?,?,0)",
                (str(uuid4()), claims["iss"], claims["sub"], "active", now),
            )
            user = s.db.execute(
                "SELECT * FROM users WHERE issuer=? AND subject=?", (claims["iss"], claims["sub"])
            ).fetchone()
            if user["status"] != "active":
                raise AuthFailure("profile_disabled", 403)
            if kind == "desktop":
                challenge = s.db.execute(
                    "DELETE FROM native_challenges WHERE nonce_hash=? AND binding=? AND expires>? RETURNING created",
                    (digest(nonce or ""), binding, now),
                ).fetchone()
                if (
                    not challenge
                    or claims["auth_time"] < challenge["created"] - 5
                    or claims["auth_time"] < now - 600
                ):
                    raise AuthFailure("fresh_mfa_required", 403)
            existing = s.db.execute(
                "SELECT r.*,d.revoked FROM device_registrations r JOIN devices d ON d.id=r.id WHERE r.user_id=? AND binding=?",
                (user["id"], binding),
            ).fetchone()
            if existing and existing["revoked"]:
                raise AuthFailure("device_revoked", 403)
            if existing:
                device = existing["id"]
            else:
                occupied = {
                    r[0]
                    for r in s.db.execute(
                        "SELECT slot FROM device_registrations WHERE user_id=? AND slot IS NOT NULL",
                        (user["id"],),
                    )
                }
                slot = next((v for v in range(self.LIMIT) if v not in occupied), None)
                if slot is None:
                    raise AuthFailure("device_limit", 409)
                device = str(uuid4())
                s.db.execute("INSERT INTO devices VALUES(?,?,?,0)", (device, user["id"], now))
                s.db.execute(
                    "INSERT INTO device_registrations VALUES(?,?,?,?,?,?,?,?)",
                    (
                        device,
                        user["id"],
                        binding,
                        kind,
                        label.strip(),
                        json.dumps(public_key) if public_key else None,
                        slot,
                        now,
                    ),
                )
            s.db.execute(
                "INSERT OR REPLACE INTO profile_names VALUES(?,?)",
                (user["id"], str(claims.get("preferred_username") or claims.get("name") or "Профиль")[:120]),
            )
            if kind == "desktop":
                s.db.execute(
                    "INSERT INTO native_device_sessions VALUES(?,?,?,?,?,?,?,0) ON CONFLICT(device_id,oidc_sid) DO UPDATE SET expires=excluded.expires,revoked=0,epoch=excluded.epoch,auth_time=excluded.auth_time",
                    (
                        str(uuid4()),
                        device,
                        user["id"],
                        claims["sid"],
                        user["epoch"],
                        claims["auth_time"],
                        now + 30 * 86400,
                    ),
                )
            return user["id"], device

    def require_web(self, row, raw):
        with self.store.lock:
            r = self.store.db.execute(
                "SELECT binding FROM device_registrations WHERE id=? AND user_id=? AND kind='web' AND slot IS NOT NULL",
                (row["device_id"], row["user_id"]),
            ).fetchone()
            if not r or not raw or not secrets.compare_digest(r["binding"], digest(raw)):
                raise AuthFailure("device_registration_required")

    def touch(self, user, device):
        with self.store.lock, self.store.db:
            self.store.db.execute(
                "UPDATE device_registrations SET last_activity=? WHERE id=? AND user_id=? AND slot IS NOT NULL",
                (int(time.time()), device, user),
            )

    def listing(self, user, current):
        with self.store.lock:
            rows = self.store.db.execute(
                "SELECT r.id,r.kind,r.label,r.last_activity,d.created,d.revoked FROM device_registrations r JOIN devices d ON d.id=r.id WHERE r.user_id=? ORDER BY d.revoked,d.created DESC,r.id LIMIT 100",
                (user,),
            ).fetchall()
            return {"limit": self.LIMIT, "devices": [dict(r) | {"current": r["id"] == current} for r in rows]}

    def revoke(self, user, device, current, confirm=False):
        s = self.store
        with s.lock, s.db:
            row = s.db.execute(
                "SELECT id FROM device_registrations WHERE user_id=? AND id=?", (user, device)
            ).fetchone()
            if not row:
                raise AuthFailure("resource_not_found", 404)
            if device == current and confirm is not True:
                raise AuthFailure("confirm_current_device", 409)
            ids = [
                r[0]
                for r in s.db.execute(
                    "SELECT oidc_sid FROM (SELECT oidc_sid,auth_time AS at FROM native_device_sessions WHERE user_id=? AND device_id=? UNION ALL SELECT oidc_sid,created AS at FROM sessions WHERE user_id=? AND device_id=?) GROUP BY oidc_sid ORDER BY max(at) DESC",
                    (user, device, user, device),
                )
            ]
            s.db.execute("UPDATE devices SET revoked=1 WHERE id=? AND user_id=?", (device, user))
            s.db.execute(
                "UPDATE sessions SET revoked=1,sealed='' WHERE device_id=? AND user_id=?", (device, user)
            )
            s.clear_revoked_credentials()
            s.db.execute(
                "UPDATE native_device_sessions SET revoked=1 WHERE user_id=? AND device_id=?", (user, device)
            )
            s.db.execute("UPDATE device_registrations SET slot=NULL WHERE user_id=? AND id=?", (user, device))
            return ids

    def native_session(self, claims, device):
        with self.store.lock:
            row = self.store.db.execute(
                """SELECT n.*,r.public_key,r.binding,u.status,u.epoch AS current_epoch,d.revoked AS device_revoked
                FROM native_device_sessions n JOIN device_registrations r ON r.id=n.device_id
                JOIN users u ON u.id=n.user_id JOIN devices d ON d.id=n.device_id
                WHERE n.device_id=? AND n.oidc_sid=? AND u.issuer=? AND u.subject=?""",
                (device, claims["sid"], claims["iss"], claims["sub"]),
            ).fetchone()
            if (
                not row
                or row["revoked"]
                or row["device_revoked"]
                or row["status"] != "active"
                or row["epoch"] != row["current_epoch"]
                or row["expires"] <= time.time()
            ):
                raise AuthFailure("device_revoked")
            return dict(row)

    def proof(self, token, public_key, method, url, credential):
        try:
            if not isinstance(token, str) or len(token) > 8192:
                raise ValueError()
            claims = JsonWebToken(["ES256"]).decode(token, public_key)
            if (
                claims.header.get("typ") != "dpop+jwt"
                or claims.header.get("alg") != "ES256"
                or public_jwk(claims.header.get("jwk", {}))[1]
                != JsonWebKey.import_key(public_key).thumbprint()
            ):
                raise ValueError()
            if (
                claims.get("htm") != method
                or claims.get("htu") != url
                or claims.get("ath") != digest_b64(credential)
                or not isinstance(claims.get("iat"), int)
                or abs(time.time() - claims["iat"]) > 60
                or not isinstance(claims.get("jti"), str)
                or not 16 <= len(claims["jti"]) <= 128
            ):
                raise ValueError()
            with self.store.lock, self.store.db:
                self.store.db.execute("DELETE FROM device_proof_replay WHERE expires<=?", (int(time.time()),))
                if self.store.db.execute("SELECT count(*) FROM device_proof_replay").fetchone()[0] >= 50000:
                    raise ValueError()
                self.store.db.execute(
                    "INSERT INTO device_proof_replay VALUES(?,?)",
                    (digest(claims["jti"]), int(time.time()) + 120),
                )
        except Exception:
            raise AuthFailure("invalid_device_proof") from None


def digest_b64(value):
    import base64
    import hashlib

    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest()).rstrip(b"=").decode()


def public_jwk(value):
    try:
        if (
            not isinstance(value, dict)
            or set(value) != {"kty", "crv", "x", "y"}
            or value["kty"] != "EC"
            or value["crv"] != "P-256"
        ):
            raise ValueError()
        key = JsonWebKey.import_key(value)
        return value, key.thumbprint()
    except Exception:
        raise AuthFailure("invalid_device_key", 422) from None
