"""Explicit loopback development control plane. Not enabled by a browser or production default."""

import json
import ssl
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
import httpx
from .auth.oidc import AuthFailure
from .mail_access.real_send import RealMailTransports


class Development:
    def __init__(self, value, store, egress=None):
        if (
            value.get("persistent_development") is not True
            or not value["oidc"].get("local_test")
            or urlsplit(value["oidc"]["origin"]).hostname not in {"localhost", "127.0.0.1"}
        ):
            raise ValueError("Development requires explicit loopback configuration")
        self.value, self.store, self.egress = value, store, egress
        self.enrollments = set()
        self.issuer = value["oidc"]["issuer"]
        self.root = Path(value["development_root"]).resolve()
        with store.lock, store.db:
            store.db.executescript("""CREATE TABLE IF NOT EXISTS dev_admissions(issuer TEXT NOT NULL,subject TEXT NOT NULL,enabled INTEGER NOT NULL,developer INTEGER NOT NULL,PRIMARY KEY(issuer,subject));
            CREATE TABLE IF NOT EXISTS dev_mail_policy(user_id TEXT PRIMARY KEY REFERENCES users(id),revision INTEGER NOT NULL,payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS dev_provider_checks(user_id TEXT NOT NULL,account_id TEXT NOT NULL,kind TEXT NOT NULL,ok INTEGER NOT NULL,checked INTEGER NOT NULL,PRIMARY KEY(user_id,account_id,kind));""")

    @contextmanager
    def enrolling(self, user, email):
        key = (user, email.strip().lower())
        with self.store.lock:
            if key in self.enrollments:
                raise AuthFailure("onboarding_busy", 409)
            self.enrollments.add(key)
        try:
            yield
        finally:
            with self.store.lock:
                self.enrollments.discard(key)

    def pending(self, principal, email, provider, password):
        # A disabled binding with seven untouched default grants was never usable.
        # Explicit retry may resume it after process interruption; revoked bindings have newer epochs.
        with self.store.lock, self.store.db:
            row = self.store.db.execute(
                "SELECT id FROM connected_accounts WHERE user_id=? AND email=? AND provider=? AND enabled=0",
                (principal.user_id, email, provider),
            ).fetchone()
            if not row:
                return None
            grants = self.store.db.execute(
                "SELECT enabled,epoch,reason FROM mail_permissions WHERE user_id=? AND account_id=?",
                (principal.user_id, row[0]),
            ).fetchall()
            if len(grants) != 7 or any(
                g["enabled"] or g["epoch"] or g["reason"] != "default_disabled" for g in grants
            ):
                return None
            self.store.db.execute(
                "INSERT OR REPLACE INTO mail_credentials VALUES(?,?,?)",
                (
                    principal.user_id,
                    row[0],
                    self.store.seal({"user": principal.user_id, "account": row[0], "password": password}),
                ),
            )
            return {"id": row[0]}

    def admitted(self, subject, verified=False, *, mfa_verified=False):
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT enabled FROM dev_admissions WHERE issuer=? AND subject=?", (self.issuer, subject)
            ).fetchone()
            self_service = self.value.get("self_service_registration") is True and mfa_verified
            if row is None and (verified or self_service):
                limit = self.value.get("self_service_limit", 100)
                if type(limit) is not int or not 1 <= limit <= 1000:
                    raise AuthFailure("registration_unavailable", 503)
                if (
                    self_service
                    and self.store.db.execute(
                        "SELECT count(*) FROM dev_admissions WHERE issuer=?", (self.issuer,)
                    ).fetchone()[0]
                    >= limit
                ):
                    raise AuthFailure("registration_capacity", 403)
                with self.store.db:
                    self.store.db.execute(
                        "INSERT INTO dev_admissions VALUES(?,?,1,0)", (self.issuer, subject)
                    )
                return
            if not row or not row[0]:
                raise AuthFailure("development_activation_required", 403)

    def developer(self, principal):
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT d.developer,d.enabled FROM dev_admissions d JOIN users u ON u.issuer=d.issuer AND u.subject=d.subject WHERE u.id=?",
                (principal.user_id,),
            ).fetchone()
            return bool(row and row["developer"] and row["enabled"])

    def require_developer(self, principal):
        if not self.developer(principal):
            raise AuthFailure("developer_required", 403)

    def policy(self, user):
        with self.store.lock:
            row = self.store.db.execute("SELECT * FROM dev_mail_policy WHERE user_id=?", (user,)).fetchone()
            return (
                {"personal": False} | dict(revision=row["revision"], **json.loads(row["payload"]))
                if row
                else dict(
                    revision=0,
                    network=False,
                    send=False,
                    personal=False,
                    providers=["yandex", "mailru"],
                    recipients=[],
                )
            )

    def configure(self, principal, expected, network, send, providers, recipients, personal=False):
        self.require_developer(principal)
        return self._configure(
            principal, expected, network, send, providers, recipients, personal, developer=True
        )

    def personal_available(self):
        return self.value.get("personal_mail_enabled") is True

    def configure_personal(self, principal, expected, enabled):
        with self.store.lock, self.store.db:
            if enabled and not self.personal_available():
                raise AuthFailure("personal_mode_unavailable", 403)
            current = self.policy(principal.user_id)
            return self._configure(
                principal,
                expected,
                enabled,
                enabled,
                current["providers"],
                current["recipients"],
                enabled,
                developer=False,
            )

    def _configure(self, principal, expected, network, send, providers, recipients, personal, *, developer):
        if (
            type(personal) is not bool
            or type(network) is not bool
            or type(send) is not bool
            or not set(providers) <= {"yandex", "mailru"}
            or not providers
            or len(providers) > 2
            or len(recipients) > 5
        ):
            raise AuthFailure("invalid_development_policy", 422)
        recipients = list(dict.fromkeys(RealMailTransports.delivery_address(a) for a in recipients))
        if send and (not network or (not recipients and not personal)):
            raise AuthFailure("recipient_policy_required", 422)
        payload = dict(
            network=network, send=send, personal=personal, providers=providers, recipients=recipients
        )
        with self.store.lock, self.store.db:
            if developer:
                self.require_developer(principal)
            elif personal and not self.personal_available():
                raise AuthFailure("personal_mode_unavailable", 403)
            if self.policy(principal.user_id)["revision"] != expected:
                raise AuthFailure("development_policy_conflict", 409)
            self.store.db.execute(
                "INSERT INTO dev_mail_policy VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET revision=excluded.revision,payload=excluded.payload",
                (principal.user_id, expected + 1, json.dumps(payload)),
            )
            # Jobs/leases admitted before a policy change must not revive after re-enable.
            self.store.db.execute(
                "UPDATE mail_permissions SET epoch=epoch+1,reason='development_policy_change' WHERE user_id=?",
                (principal.user_id,),
            )
        return self.policy(principal.user_id)

    def guard(self, user, revision):
        if self.policy(user)["revision"] != revision:
            raise AuthFailure("permission_revoked", 403)

    def owner(self, user, enrolling=None):
        policy = self.policy(user)
        with self.store.lock:
            addresses = [
                row[0]
                for row in self.store.db.execute(
                    "SELECT email FROM connected_accounts WHERE user_id=? AND enabled=1", (user,)
                )
            ]
        if enrolling and enrolling not in addresses:
            addresses.append(enrolling)
        if not addresses:
            addresses = [
                "unconfigured@invalid.test"
            ]  # constructor only; no owned account can use this placeholder
        dev = self
        revision = policy["revision"]

        class Bound(RealMailTransports):
            def enrollment(self):
                dev.guard(user, revision)
                return super().enrollment()

        return Bound(
            network_authorized=policy["network"],
            approved_mailboxes=addresses,
            send_authorized=policy["send"],
            personal_delivery=policy["personal"],
            approved_providers=policy["providers"],
            approved_senders=addresses if policy["send"] else [],
            approved_recipients=policy["recipients"],
            egress=self.egress,
        )

    async def remembered(self, claims):
        observer = json.loads(Path(self.value["observer_file"]).read_text())
        base = self.issuer.split("/realms/")[0]
        realm = self.issuer.split("/realms/")[1]
        try:
            async with httpx.AsyncClient(
                verify=ssl.create_default_context(
                    cafile=self.value["oidc"].get("identity_ca_file", self.value["tls_cert"])
                ),
                trust_env=False,
                timeout=2,
            ) as client:
                response = await client.post(
                    self.issuer + "/protocol/openid-connect/token",
                    data={"grant_type": "client_credentials", "scope": "kc-admin-api"},
                    auth=(observer["client_id"], observer["client_secret"]),
                )
                response.raise_for_status()
                access = response.json()["access_token"]
                response = await client.get(
                    base + "/admin/realms/" + realm + "/users/" + claims["sub"] + "/sessions",
                    headers={"Authorization": "Bearer " + access},
                )
                response.raise_for_status()
                matches = [
                    s
                    for s in response.json()
                    if s.get("id") == claims["sid"]
                    and s.get("userId") == claims["sub"]
                    and self.value["oidc"]["client_id"] in s.get("clients", {}).values()
                ]
                if len(matches) != 1 or type(matches[0].get("rememberMe")) is not bool:
                    raise ValueError()
                return matches[0]["rememberMe"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise AuthFailure("identity_unavailable", 503) from None


class DevelopmentTransports:
    real_mail = True
    read_only = False  # owner-specific capability/egress is checked before operation and credentials

    def __init__(self, development):
        self.development = development

    def owner(self, user, enrolling=None):
        return self.development.owner(user, enrolling)
