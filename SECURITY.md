# Security и Privacy

Куверт — source-only Preview, не production mail service. Не публикуйте passwords/tokens, почту, SQLite или приватные логи в issues. Для чувствительной находки согласуйте приватный канал с владельцем; непроверенный security email/SLA не обещается.

## Реализовано

- Keycloak/OIDC/MFA, server-side token lifecycle, opaque HttpOnly/Secure cookies, CSRF/Origin, online session validity, rotation/family и device revoke.
- Owner/workspace/account isolation, trusted context, независимые purpose grants и policy/credential epochs.
- Desktop local-first, private inherited pipes, instance/generation fences, workspace lock, OS vault или явный memory-only режим; plaintext credential fallback отсутствует.
- Fixed provider/TLS/egress boundaries, bounded resources, consent/grants и rate/volume limits. Это не open SMTP relay.
- Durable drafts/CAS, immutable source/MIME, original UUID и отдельный Outbox/Sent ledger. Нет blind SMTP/APPEND retry после uncertainty.
- React-escaped plain-text reading; HTML не выполняется, внешние изображения автоматически не загружаются.

## Ограничения

Desktop SQLite пока не шифруется приложением. Web runtime видит обрабатываемую почту и unlocked credentials; encrypted vault не защищает от уже скомпрометированного активного сервера. Browser recovery — optional plaintext IndexedDB, не часть Remember Me.

Logout/revoke не стирает offline устройства и не отзывает пароль приложения у провайдера. Account erasure, retention/backup anti-restore, cache encryption rollout и Web content minimization ещё требуют реализации/приёмки.

Native crypto/runtime, отдельное обновление Python TLS, complete notices/SBOM и clean-machine acceptance остаются release gates. Public Web дополнительно требует production HTTPS/Keycloak, abuse controls, monitoring, backups/retention и deployment review. Source publication не закрывает эти gates и не выпускает installer.

Автоматические тесты — synthetic data/providers и disposable browser/storage. Они не заменяют real provider, native GUI или installer acceptance. Windows workflows в этом репозитории manual-only и blocked от выполнения. [Разработка](DEVELOPMENT.md), [Desktop](DESKTOP_SETUP.md), [third-party notices](THIRD_PARTY_NOTICES.md).
