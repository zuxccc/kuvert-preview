"""OIDC transport + library JWT validation. No passwords or MFA implementation here."""

from dataclasses import dataclass, field
import time
import ssl
from urllib.parse import urlsplit
import warnings

import anyio
from authlib.integrations.httpx_client import AsyncOAuth2Client

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    from authlib.jose import JsonWebToken
import httpx


class AuthFailure(Exception):
    def __init__(self, code="authentication_failed", status=401):
        self.code, self.status = code, status


@dataclass(frozen=True)
class WebConfig:
    origin: str
    issuer: str
    client_id: str
    client_secret: str = field(repr=False)
    local_test: bool = False
    session_ttl: int = 300
    introspection_deadline: float = 2.0
    session_lifecycle: bool = False  # explicit rollout; legacy accepted fixture remains reproducible
    idle_ttl: int = 1800
    remember_ttl: int = 30 * 86400
    online_max: int = 30 * 86400
    identity_ca_file: str | None = None
    recovery_codes: bool = False
    fresh_mfa_ttl: int = 600
    trusted_devices: bool = False
    native_client_id: str | None = None
    device_revoker_id: str | None = None
    device_revoker_secret: str | None = field(default=None, repr=False)

    def __post_init__(self):
        origin, issuer = urlsplit(self.origin), urlsplit(self.issuer)
        if (
            (
                self.trusted_devices
                and (
                    not isinstance(self.native_client_id, str)
                    or not 1 <= len(self.native_client_id) <= 128
                    or self.native_client_id == self.client_id
                    or issuer.scheme != "https"
                    or bool(self.device_revoker_id) != bool(self.device_revoker_secret)
                )
            )
            or (self.recovery_codes and not self.local_test)
            or origin.scheme != "https"
            or not origin.hostname
            or origin.path
            or origin.query
            or origin.fragment
            or origin.username
            or origin.password
            or not self.client_secret
            or not self.client_id
            or issuer.query
            or issuer.fragment
            or issuer.username
            or issuer.password
            or not issuer.hostname
            or self.issuer.endswith("/")
            or self.origin.endswith("/")
            or not 1 <= self.session_ttl <= 3600
            or not 0 < self.introspection_deadline <= 2
            or not 1 <= self.idle_ttl <= 1800
            or not 1 <= self.remember_ttl <= 30 * 86400
            or not 1 <= self.online_max <= 30 * 86400
            or not 1 <= self.fresh_mfa_ttl <= 600
            or (
                not self.local_test
                and (self.idle_ttl != 1800 or self.remember_ttl != 30 * 86400 or self.fresh_mfa_ttl != 600)
            )
        ):
            raise ValueError("invalid web security configuration")
        if self.local_test:
            if origin.hostname not in {"localhost", "127.0.0.1"} or issuer.hostname not in {
                "localhost",
                "127.0.0.1",
            }:
                raise ValueError("test mode requires loopback")
        elif issuer.scheme != "https":
            raise ValueError("production requires HTTPS issuer")
        if issuer.scheme not in {"http", "https"}:
            raise ValueError("invalid issuer")

    @property
    def callback(self):
        return self.origin + "/auth/callback"


class OIDC:
    def __init__(self, config, transport=None):
        self.config, self.transport = config, transport

    async def _request(self, method, url, *, missing_ok=False, **kwargs):
        try:
            with anyio.fail_after(self.config.introspection_deadline):
                async with httpx.AsyncClient(
                    transport=self.transport,
                    verify=ssl.create_default_context(cafile=self.config.identity_ca_file)
                    if self.config.identity_ca_file
                    else True,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=self.config.introspection_deadline,
                ) as client:
                    response = await client.request(method, url, **kwargs)
                    if response.status_code >= 500:
                        raise AuthFailure("identity_unavailable", 503)
                    if missing_ok and method == "DELETE" and response.status_code == 404:
                        return {}  # Keycloak checks manage permission before its missing-session response
                    response.raise_for_status()
                    return response.json() if response.content else {}
        except AuthFailure:
            raise
        except (httpx.RequestError, TimeoutError):
            raise AuthFailure("identity_unavailable", 503) from None
        except (ValueError, httpx.HTTPStatusError):
            raise AuthFailure() from None

    async def discovery(self):
        metadata = await self._request("GET", self.config.issuer + "/.well-known/openid-configuration")
        if metadata.get("issuer") != self.config.issuer:
            raise AuthFailure()
        # Trusted configured Keycloak realm only; no endpoints taken from a token or arbitrary discovery host.
        prefix = self.config.issuer + "/protocol/openid-connect/"
        for key, suffix in [
            ("authorization_endpoint", "auth"),
            ("token_endpoint", "token"),
            ("jwks_uri", "certs"),
            ("introspection_endpoint", "token/introspect"),
            ("revocation_endpoint", "revoke"),
        ]:
            if metadata.get(key) != prefix + suffix:
                raise AuthFailure()
        return metadata

    async def authorization(self, state, nonce, verifier):
        metadata = await self.discovery()
        async with AsyncOAuth2Client(
            self.config.client_id,
            self.config.client_secret,
            redirect_uri=self.config.callback,
            scope="openid",
            code_challenge_method="S256",
        ) as client:
            url, _ = client.create_authorization_url(
                metadata["authorization_endpoint"],
                state=state,
                nonce=nonce,
                code_verifier=verifier,
                acr_values="mfa",
                prompt="login",
                max_age=0,
                claims='{"id_token":{"acr":{"essential":true,"values":["mfa"]}}}',
            )
            return url

    async def exchange(self, code, verifier, nonce):
        metadata = await self.discovery()
        # Authlib handles client authentication and the OAuth authorization-code exchange.
        try:
            with anyio.fail_after(self.config.introspection_deadline):
                async with AsyncOAuth2Client(
                    self.config.client_id,
                    self.config.client_secret,
                    redirect_uri=self.config.callback,
                    trust_env=False,
                    transport=self.transport,
                    verify=ssl.create_default_context(cafile=self.config.identity_ca_file)
                    if self.config.identity_ca_file
                    else True,
                    timeout=self.config.introspection_deadline,
                    token_endpoint_auth_method="client_secret_basic",
                ) as client:
                    tokens = await client.fetch_token(
                        metadata["token_endpoint"],
                        code=code,
                        code_verifier=verifier,
                        grant_type="authorization_code",
                    )
        except (TimeoutError, httpx.RequestError):
            raise AuthFailure("identity_unavailable", 503) from None
        except Exception:
            raise AuthFailure() from None
        jwks = await self._request("GET", metadata["jwks_uri"])
        claims = self.validate(tokens.get("id_token", ""), jwks, nonce)
        if not tokens.get("access_token") or not isinstance(tokens.get("expires_in"), (int, float)):
            raise AuthFailure()
        return claims, tokens

    async def refresh(self, refresh_token, nonce):
        # Online refresh only. Caller records consumption before I/O; no retry on lost ACK.
        metadata = await self.discovery()
        tokens = await self._request(
            "POST",
            metadata["token_endpoint"],
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            auth=(self.config.client_id, self.config.client_secret),
        )
        jwks = await self._request("GET", metadata["jwks_uri"])
        claims = self.validate(tokens.get("id_token", ""), jwks, nonce, refresh=True)
        if (
            not tokens.get("access_token")
            or not tokens.get("refresh_token")
            or not isinstance(tokens.get("expires_in"), (int, float))
        ):
            raise AuthFailure()
        return claims, tokens

    def validate(self, token, jwks, nonce, refresh=False):
        try:
            claims = JsonWebToken(["RS256"]).decode(
                token,
                jwks,
                claims_options={
                    "iss": {"essential": True, "value": self.config.issuer},
                    "aud": {"essential": True, "value": self.config.client_id},
                    **({"nonce": {"essential": True, "value": nonce}} if not refresh else {}),
                    **{k: {"essential": True} for k in ["exp", "iat", "sub", "auth_time", "sid"]},
                },
            )
            claims.validate(leeway=0)
            if refresh and "nonce" in claims and claims["nonce"] != nonce:
                raise ValueError("nonce")
            audience = claims["aud"]
            if (
                isinstance(audience, list)
                and len(audience) > 1
                and claims.get("azp") != self.config.client_id
            ):
                raise ValueError("azp")
            if (
                claims.get("azp", self.config.client_id) != self.config.client_id
                or claims.get("acr") != "mfa"
            ):
                raise ValueError("assurance")
            if (
                not isinstance(claims["auth_time"], int)
                or claims["auth_time"] > time.time() + 5
                or not isinstance(claims["iat"], int)
                or claims["iat"] > time.time() + 5
                or not isinstance(claims["sub"], str)
                or not claims["sub"]
                or not isinstance(claims["sid"], str)
                or not claims["sid"]
            ):
                raise ValueError("claims")
            return dict(claims)
        except Exception:
            raise AuthFailure() from None

    async def active(self, access_token, subject, sid):
        result = await self._request(
            "POST",
            self.config.issuer + "/protocol/openid-connect/token/introspect",
            data={"token": access_token, "token_type_hint": "access_token"},
            auth=(self.config.client_id, self.config.client_secret),
        )
        checks = {
            "active": result.get("active") is True,
            "subject": result.get("sub") == subject,
            "client": result.get("client_id") == self.config.client_id,
            "sid": result.get("sid") == sid,
            "assurance": result.get("acr") == "mfa",
            "expiration": result.get("exp", 0) > time.time(),
        }
        if not all(checks.values()):
            import logging

            logging.getLogger("email_messenger.identity").warning("Introspection checks: %s", checks)
            raise AuthFailure("session_expired")

    async def revoke_grant(self, refresh_token):
        if refresh_token:
            await self._request(
                "POST",
                self.config.issuer + "/protocol/openid-connect/revoke",
                data={"token": refresh_token, "token_type_hint": "refresh_token"},
                auth=(self.config.client_id, self.config.client_secret),
            )
