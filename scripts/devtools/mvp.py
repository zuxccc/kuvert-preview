"""Explicit, additive local MVP policy rollout. No IdP user or database mutation."""

import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit


def enable(config, root):
    if (
        config.get("persistent_development") is not True
        or config["oidc"].get("local_test") is not True
        or config["oidc"].get("session_lifecycle") is not True
        or urlsplit(config["oidc"]["origin"]).hostname not in {"localhost", "127.0.0.1"}
    ):
        raise RuntimeError("MVP rollout requires an explicit local development environment")
    value = {**config, "self_service_registration": True, "personal_mail_enabled": True}
    value.setdefault("self_service_limit", 100)
    if value != config:
        with tempfile.NamedTemporaryFile(mode="w", dir=root, prefix=".mvp-config-", delete=False) as output:
            temporary = Path(output.name)
            os.fchmod(output.fileno(), 0o600)
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.replace(temporary, root / "config.json")
        finally:
            temporary.unlink(missing_ok=True)
    print(
        "Local MVP enabled: self-service MFA login, owner-consented personal mail. Developer role, existing grants, keys and data unchanged."
    )
