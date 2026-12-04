"""Small allowlisted profiles. No discovery, arbitrary hosts or capability guesses."""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

ProviderId = Literal["yandex", "mailru"]


@dataclass(frozen=True)
class ProviderProfile:
    id: ProviderId
    title: str
    imap_host: str
    smtp_host: str
    imap_port: int = 993
    smtp_port: int = 465


YANDEX = ProviderProfile("yandex", "Яндекс Почта", "imap.yandex.com", "smtp.yandex.com")
MAILRU = ProviderProfile("mailru", "Mail.ru", "imap.mail.ru", "smtp.mail.ru")
PROFILES = MappingProxyType({p.id: p for p in (YANDEX, MAILRU)})


def get_profile(provider: str = "yandex") -> ProviderProfile:
    try:
        return PROFILES[provider]
    except (KeyError, TypeError):
        raise ValueError("Неизвестный почтовый провайдер.") from None
