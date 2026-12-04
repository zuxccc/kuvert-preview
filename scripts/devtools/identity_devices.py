"""Explicit additive N4 rollout. Does not replace realm/users/keys or mail databases."""

import json
import os
from pathlib import Path
import secrets
import tempfile
from urllib.parse import quote, urlsplit


def configure(api, token, config, root):
    if (
        config.get("persistent_development") is not True
        or not config["oidc"].get("session_lifecycle")
        or urlsplit(config["oidc"]["origin"]).hostname not in {"localhost", "127.0.0.1"}
    ):
        raise RuntimeError("N4 rollout requires an explicit persistent loopback development root")
    realm = config["oidc"]["issuer"].rsplit("/realms/", 1)[1]
    base = "/admin/realms/" + quote(realm, safe="")
    native = "email-messenger-desktop"
    mapper = {
        "name": "native-bff-audience",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "config": {
            "included.custom.audience": config["oidc"]["client_id"],
            "access.token.claim": "true",
            "id.token.claim": "false",
        },
    }
    representation = {
        "clientId": native,
        "enabled": True,
        "publicClient": True,
        "standardFlowEnabled": True,
        "directAccessGrantsEnabled": False,
        "implicitFlowEnabled": False,
        "serviceAccountsEnabled": False,
        # Keycloak 26.8.2 RedirectUtils normalizes HTTP loopback ports to the default port (omitted in URI).
        "redirectUris": ["http://127.0.0.1/oidc/callback"],
        "webOrigins": [],
        "defaultClientScopes": ["profile", "basic", "acr"],
        "fullScopeAllowed": False,
        "protocolMappers": [
            mapper,
            {
                "name": "execution-derived-amr",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-amr-mapper",
                "config": {"id.token.claim": "true", "access.token.claim": "true"},
            },
        ],
        "attributes": {"pkce.code.challenge.method": "S256", "default.acr.values": "mfa"},
    }
    existing = api(base + "/clients?clientId=" + native, token=token)
    if existing:
        # Only this dedicated product client is updated, never user records or realm flow policy.
        api(base + "/clients/" + existing[0]["id"], representation, token, method="PUT")
    else:
        api(base + "/clients", representation, token, method="POST")
    native_client = api(base + "/clients?clientId=" + native, token=token)[0]
    scopes = {scope["name"]: scope["id"] for scope in api(base + "/client-scopes", token=token)}
    # Built-in dynamic claims: basic supplies auth_time; acr maps the actual flow LoA.
    for name in ["profile", "basic", "acr"]:
        if name not in scopes:
            raise RuntimeError("Required native OIDC scope missing: " + name)
        api(
            base + "/clients/" + native_client["id"] + "/default-client-scopes/" + scopes[name],
            token=token,
            method="PUT",
        )
    revoker = "email-messenger-device-revoker"
    existing = api(base + "/clients?clientId=" + revoker, token=token)
    secret = config["oidc"].get("device_revoker_secret")
    if not existing:
        secret = secrets.token_urlsafe(48)
        api(
            base + "/clients",
            {
                "clientId": revoker,
                "enabled": True,
                "publicClient": False,
                "secret": secret,
                "serviceAccountsEnabled": True,
                "standardFlowEnabled": False,
                "directAccessGrantsEnabled": False,
                "implicitFlowEnabled": False,
                "optionalClientScopes": ["kc-admin-api"],
            },
            token,
            method="POST",
        )
        existing = api(base + "/clients?clientId=" + revoker, token=token)
    if not secret:
        secret = api(base + "/clients/" + existing[0]["id"] + "/client-secret", token=token)["value"]
    if "kc-admin-api" not in scopes:
        raise RuntimeError("Required Keycloak admin audience scope missing")
    api(
        base + "/clients/" + existing[0]["id"] + "/optional-client-scopes/" + scopes["kc-admin-api"],
        token=token,
        method="PUT",
    )
    account = api(base + "/clients/" + existing[0]["id"] + "/service-account-user", token=token)
    manager = api(base + "/clients?clientId=realm-management", token=token)[0]
    role = api(base + "/clients/" + manager["id"] + "/roles/manage-users", token=token)
    api(
        base + "/users/" + account["id"] + "/role-mappings/clients/" + manager["id"],
        [role],
        token,
        method="POST",
    )
    value = {
        **config,
        "oidc": {
            **config["oidc"],
            "trusted_devices": True,
            "native_client_id": native,
            "device_revoker_id": revoker,
            "device_revoker_secret": secret,
        },
    }
    with tempfile.NamedTemporaryFile(mode="w", dir=root, prefix=".n4-config-", delete=False) as output:
        temporary = Path(output.name)
        os.fchmod(output.fileno(), 0o600)
        json.dump(value, output)
        output.flush()
        os.fsync(output.fileno())
    try:
        os.replace(temporary, Path(root) / "config.json")
    finally:
        temporary.unlink(missing_ok=True)
    return value
