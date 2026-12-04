# Куверт / Kuvert

**Электронная почта в формате переписки.** Куверт собирает письма одного контакта в чат, сохраняя настоящие email-цепочки: ответ продолжает выбранную тему, новая тема начинает независимую цепочку.

В обычной почте переписка с человеком разбивается на множество тем. Куверт объединяет контактный контекст, но не теряет связь писем и не объединяет цепочки только по совпадению Subject.

![Web: светлая тема, синтетические данные](docs/screenshots/light.png)

[Тёмная тема](docs/screenshots/dark.png) · [Запуск Web](WEB_SETUP.md) · [Windows Desktop](DESKTOP_SETUP.md)

## Что работает

- Несколько аккаунтов Яндекс/Mail.ru, переключение аккаунтов и контактные чаты.
- Inbox/Dialogs — представления переписок; групповые переписки выделяются консервативно.
- Plain-text чтение, новая переписка, Reply/Continue/New Topic и сохранение активной темы.
- Durable drafts, revisions/CAS, reload/recovery и явный конфликт вкладок вместо потери текста.
- Общий MIME/SMTP engine, исходный send UUID, Outbox и независимый Sent ledger/reconciliation. Unknown outcome не вызывает автоматическую повторную отправку.
- Web: Keycloak/OIDC/MFA, username registration, recovery codes, remembered login, профильные permissions и изоляция workspace.
- Desktop: локальный Mail Core и данные, private pipe IPC, Windows Credential Manager либо явно выбранные memory-only credentials. Локальная почта не требует нашего VPS.

![Desktop frontend: синтетический IPC, настройки темы](docs/screenshots/desktop.png)

Скриншоты получены из собранного работающего React UI. Письма и аккаунты вымышлены. Desktop-кадр показывает настоящий frontend entry с synthetic IPC; он не доказывает проверку native window или нового installer.

## Стек и устройство

React18 + TypeScript + Vite; Python/FastAPI и SQLite; Keycloak; Tauri2 с packaged Python sidecar на Windows. Web и Desktop используют общие UI/composer и Mail Core, но отдельные session/transport adapters. [Архитектура](ARCHITECTURE.md).

Для уже настроенной Web development-среды достаточно:

```sh
./scripts/dev up
```

UI по умолчанию: `https://127.0.0.1:19443`. Для новой машины — [WEB_SETUP](WEB_SETUP.md); для Windows — [DESKTOP_SETUP](DESKTOP_SETUP.md). [Разработка и тесты](DEVELOPMENT.md).

## Ограничения

Это source-only Preview, не production mail service. Нет HTML viewer, rich-text/attachments compose, полноценного поиска, local read/unread, автодополнения и Push. Полный To/Cc/Bcc/Reply All composer пока не заявляется. IMAP-папки в настройках информационные.

Desktop SQLite пока не шифруется приложением; Web хранит серверный кеш, черновики и evidence отправки. Encrypted vault не скрывает разблокированные данные от активного сервера. SMTP accepted не означает доставку; logout/revoke не является удалённым стиранием данных. [Security](SECURITY.md).

Непроверенный Windows installer здесь не публикуется. Public Web deployment и binary release имеют отдельные gates; Windows workflows в этом source-only репозитории заблокированы от выполнения.

## Дальше

Безопасное HTML-чтение, local read/unread, поиск, подсказки адресатов/тем и контекстные меню; затем улучшение локальной защиты данных и минимизация серверного хранения. Эти функции не имитируются текущим интерфейсом.

Авторские права сохраняются; OSS-лицензия для собственного кода пока не назначена. [COPYRIGHT](COPYRIGHT.md) · [Third-party notices](THIRD_PARTY_NOTICES.md).
