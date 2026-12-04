# Безопасность и границы Preview

Это source preview, не production-сертификация. Используйте отдельные тестовые ящики и никогда не публикуйте runtime, базы, ключи или логи.

## Реализовано

- Keycloak/OIDC/MFA/recovery; server-side tokens, opaque HttpOnly/Secure cookies, CSRF/Origin, session rotation/revocation и trusted devices.
- Owner/workspace/account isolation; независимые purpose grants и epoch/generation fences.
- Encrypted credential vault, verified TLS, provider allowlists, DNS/egress protections, bounded resources и personal/restricted QA policies.
- Durable drafts/CAS, original send UUID, immutable source/MIME и запрет blind SMTP/APPEND retry после unknown outcome.
- HTML allowlist и opaque iframe с точным `sandbox="allow-scripts"`. Выполняется только наш статический CSP SHA-256-hashed измеритель. Скрипты отправителя, inline handlers, eval, формы и внешние ресурсы запрещены.
- postMessage содержит только ID и числовые размеры: проверяются child source, opaque origin, ID, точная структура и пределы. Нет доступа к DOM родителя/дочернего документа между origins. Глобальный CSP приложения не ослаблен.
- CID PNG/JPEG ограничены форматом, размером и геометрией. Remote images по умолчанию OFF; локальный Preview не включает image relay и не раскрывает IP прямой загрузкой.

## Что не обещается

Web SQLite содержит почтовый кеш, drafts и отправочные evidence; всё это не является E2EE. Разблокированный vault не защищает от уже скомпрометированного активного сервера. Шифрование кеша, retention/erasure/backup contracts и production privacy остаются отдельными незавершёнными задачами. Удалять protected pending/unknown evidence ради очистки нельзя.

Logout/revoke блокирует новые профильные операции, но не стирает offline-данные и не отзывает пароль приложения у провайдера. SMTP acceptance не доказывает доставку. Внешний image URL может отслеживать открытие даже через отдельно размещённый proxy; здесь такой relay не настроен. Строгий sandbox блокирует popup-ссылки, а большие/сложные письма имеют безопасный fallback.

Публичный сервер, production Keycloak, anti-abuse/monitoring/backup validation и binary redistribution не проверены данным source preview. Не открывайте development BFF в интернет и не отключайте TLS/MFA ради запуска.

## Проверки и сообщения о проблемах

Synthetic backend/frontend/Chromium/Firefox tests, XSS/CSP/SSRF/owner/grant/draft/Outbox regressions выполняются изолированно. Инструкции и ограничения clean-room проверки — [DEVELOPMENT](DEVELOPMENT.md). Отсутствие срабатываний secret scanner не является гарантией отсутствия утечек.

Не отправляйте реальные пароли, токены, MIME или письма в публичный issue. Для сообщения об уязвимости используйте доступный private security reporting GitHub; если канал недоступен, сначала согласуйте безопасный канал без раскрытия exploit/secrets публично.
