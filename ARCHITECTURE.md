# Архитектура

```mermaid
flowchart LR
  UI[Shared React App / DurableComposer] --> W[Web session transport]
  UI --> T[Tauri native commands]
  W --> B[HTTPS FastAPI BFF]
  B --> P[PrincipalContext / MailPolicy / WorkspaceResolver]
  P --> S[Owner-bound server Mail Core]
  T --> IPC[Private inherited pipes]
  IPC --> L[Local Python Mail Core]
  S --> M[Allowed IMAP / SMTP providers]
  L --> M
  B --> K[Keycloak OIDC/MFA]
  T --> K
```

`backend/` содержит общий MIME/provider/threading, contact projections, drafts, Outbox/Sent и SQLite. Web и Desktop не имеют отдельных send engines. Shared frontend — `App`, `DurableComposer`, settings и message UI; platform boundaries — `web-api.ts`, `WebProfile`, `desktop.ts`, `DesktopProfile`.

Личный чат группируется по контакту; email thread сохраняет Message-ID/In-Reply-To/References. Subjects одинакового текста не объединяют цепочки. Inbox/Dialogs — projections; сведения о серверных папках не являются произвольным folder browser.

Web проверяет IdP/session/device, CSRF/Origin, owner и purpose grants/epochs. Browser не задаёт владельца и не получает provider credentials. Active idle30мин, технические credentials≤300с, remembered login≤30дней в пределах действительных IdP deadlines. Rotation/family и `X-EM-Session` ограждают поздние ответы.

Desktop запускает локальный packaged Python sidecar через private pipe IPC, без HTTP fallback. Instance/workspace generation и lock защищают ownership. Mail/SQLite/provider connections локальны. Native OIDC использует system browser/PKCE/state/nonce/MFA; workspace связан с проверенным issuer/sub. Локальная почта не требует облачного входа.

Draft revisions/CAS и immutable send source/MIME с original UUID сохраняются в SQLite. Outbox и Sent evidence независимы: accepted SMTP не означает доставку или успешный APPEND. HTTP timeout не доказывает, что письмо не принято; unknown не разрешает blind retry. Полный outgoing MIME≤15МиБ проверяется до DATA, incoming и QA budgets отдельны.

Desktop cache сейчас plaintext; Web сохраняет mail content/drafts/evidence и encrypted credentials. Browser recovery — opt-in plaintext IndexedDB с user/workspace/account namespaces; appearance preference отдельно от mail/auth. [Security](SECURITY.md).
