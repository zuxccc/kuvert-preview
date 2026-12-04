"""Separate self recognition and documented external contact alias policies."""

import re
from dataclasses import dataclass
from typing import Callable

YANDEX_DOMAINS = frozenset({"yandex.ru", "yandex.com", "yandex.by", "yandex.kz", "ya.ru"})


def is_self(account: str, address: str, provider: str | None = None) -> bool:
    own, candidate = account.lower(), address.lower()
    if own == candidate:
        return True
    if provider != "yandex" or own.count("@") != 1 or candidate.count("@") != 1:
        return False
    local, domain = own.rsplit("@", 1)
    other, other_domain = candidate.rsplit("@", 1)
    # Only documented native-domain aliases of THIS account. No custom-domain,
    # plus-tag, phone-login or cross-provider inference from message headers.
    return (
        domain in YANDEX_DOMAINS
        and other_domain in YANDEX_DOMAINS
        and local.replace("-", ".") == other.replace("-", ".")
    )


def direction(account, senders, role, provider=None):
    own_sender = len(senders) == 1 and is_self(account, senders[0], provider)
    return (
        "outgoing"
        if role == "sent" and own_sender
        else "incoming"
        if len(senders) == 1 and not own_sender
        else "unknown"
    )


# External identity policies are independent of the connected account/provider.
# A logical key is never a delivery address or evidence of sender authenticity.
def _yandex_login(local: str) -> str | None:
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", local):
        return None
    return local.lower().replace("-", ".")


@dataclass(frozen=True)
class ProviderAliasPolicy:
    name: str
    domains: frozenset[str]
    normalize_login: Callable[[str], str | None]

    def key(self, raw: str) -> str | None:
        if raw.count("@") != 1:
            return None
        local, domain = raw.rsplit("@", 1)
        if domain.lower() not in self.domains:
            return None
        normalized = self.normalize_login(local)
        return self.name + ":" + normalized if normalized is not None else None


EXTERNAL_ALIAS_POLICIES = (ProviderAliasPolicy("yandex-native-v1", YANDEX_DOMAINS, _yandex_login),)


def contact_key(raw: str) -> str:
    for policy in EXTERNAL_ALIAS_POLICIES:
        key = policy.key(raw)
        if key is not None:
            return key
    # No Gmail/Workspace/Mail.ru/Outlook/custom-domain heuristics.
    return "address:" + raw


def equivalent_contacts(left: str, right: str) -> bool:
    return contact_key(left) == contact_key(right)
