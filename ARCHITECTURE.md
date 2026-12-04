# Архитектура Web Preview

```mermaid
flowchart LR
  UI[React: чаты / composer / чтение] --> B[HTTPS FastAPI BFF]
  B --> K[Keycloak: OIDC / MFA]
  B --> P[Principal / workspace / grants / epochs]
  P --> M[Общий Python Mail Core]
  M --> S[SQLite: кеш / drafts / Outbox / Sent]
  M --> I[Разрешённые IMAP / SMTP endpoints]
  UI --> H[Opaque HTML iframe: sandbox allow-scripts]
```

Mail Core переиспользуется: нет второго Web send engine. Контакт объединяет разговор, а Message-ID/In-Reply-To/References сохраняют самостоятельные email-ветки. Subjects одинакового текста не объединяют цепочки. Inbox/Dialogs — проекции, а сведения о серверных папках не являются произвольным folder browser.

Web использует opaque HttpOnly cookies и server-side OIDC/refresh credentials. Idle30мин; технические credentials≤300с; Remember Me≤30дней в пределах действительной IdP-сессии. CSRF, introspection, owner/workspace/account checks, grants/epochs и session/generation fences ограждают поздние ответы. При недоступном IdP авторизация не обходится.

Синхронизация имеет отдельный bounded lifecycle: IMAP/DNS/connect/TLS ограничены бюджетом; один mailbox sync не запускается параллельно; потерянный ответ проверяется по correlation status, а не повторным POST. Onboarding тоже имеет отдельный timeout и reconciliation.

Черновики используют CAS/revisions и opt-in browser recovery. Immutable send source/MIME и исходный UUID связаны с Outbox; неизвестные SMTP/APPEND результаты не превращаются в обычный failed и не повторяются автоматически. SMTP accepted и Sent persisted различаются.

HTML — отдельная display projection, исходные MIME/долговечные отправки не переписываются ради оформления. Sanitizer сохраняет безопасные таблицы/inline CSS и bounded CID PNG/JPEG. Owner-guarded HTML endpoint имеет собственный CSP: только фиксированный SHA-256-хэш измерителя, без sender JS/handlers/eval/remote resources. Iframe имеет только `allow-scripts`, без same-origin. Parent получает только размеры и correlation ID, проверяя source/origin/schema/bounds. ResizeObserver меняет высоту; обычная вертикальная прокрутка принадлежит истории. Отказ/очень большая высота/сложность дают явный fallback.

Внешний relay по умолчанию выключен. Предусмотренный optional pipeline имеет SSRF/DNS/TLS/redirect/resource/owner/consent ограничения, но не включается самим наличием кода. Уникальный URL может сообщить отправителю об открытии даже через отдельный relay.

Экспорт ориентирован на Web. Native delivery/installer/workflows исключены. Некоторые platform seams и backend helpers сохранены ради shared типов и device/isolation contract tests; они не делают этот репозиторий готовым Desktop-продуктом. [SOURCE_INVENTORY](SOURCE_INVENTORY.md).
