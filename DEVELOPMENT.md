# Разработка

| Путь | Содержимое |
|---|---|
| `backend/` | общий Mail Core, Web identity/policy, durable storage |
| `frontend/src/` | shared UI/composer и Web/Desktop adapters |
| `desktop/` | Tauri runtime/capabilities и locked build config |
| `scripts/devtools/` | постоянная loopback development-среда |
| `scripts/desktop/` | единый build/freeze/verify/portable pipeline |
| `scripts/review/` | безопасные read-only проверки файлов и ссылок |
| `tests/`, `frontend/tests/` | synthetic unit/integration/DOM tests |

[Web setup](WEB_SETUP.md) · [Desktop setup](DESKTOP_SETUP.md). Не запускайте standard Desktop entrypoint на личном OS vault ради smoke: временный data directory сам по себе его не изолирует. Используйте fail-keyring tests/synthetic smoke entry. Пользовательская среда не является fixture.

```sh
.venv/bin/python -m pip install -r requirements-web.txt -r requirements-keyring.txt
.venv/bin/python -m pytest -q
.venv/bin/ruff check backend scripts tests
npm ci --prefix frontend
npm test --prefix frontend
npm run typecheck --prefix frontend
npm run build --prefix frontend
git diff --check
```

DOM требует отдельный Playwright1.56.1 test tool и Chromium; production package-lock не расширяется. После build, из `frontend/`:

```sh
REQUIRE_M1_BROWSER=1 node --test --test-concurrency=1 tests/kuvert.browser.test.mjs tests/real-read.browser.test.mjs tests/session-renewal.browser.test.mjs
```

На Windows можно использовать установленный Edge (`KUVERT_BROWSER_CHANNEL=msedge`). Node запускайте из обычного Windows path, не WSL UNC. Только built assets/tests копируются в отдельный test directory рядом с подготовленным Playwright, не пользовательские данные. Fixtures перехватывают localhost origin, mail/IdP/IPC synthetic.

Optional SQLCipher test может SKIP при отсутствии отдельно проверенной библиотеки. Исторический tag-baseline comparison SKIP в новой source-only истории. Это не разрешает установить неизвестную crypto wheel ради зелёного отчёта. Недоступные инструменты явно отмечаются BLOCKED.

Не меняйте auth, grants, CAS, original UUID/unknown semantics ради UX. Не удалять protected draft/evidence. Без отдельного разрешения — никаких real mail операций, migrations, deployment или binary release. Авторские права и dependency notices: [COPYRIGHT](COPYRIGHT.md), [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES.md).
