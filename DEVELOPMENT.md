# Разработка Web Preview

| Путь | Назначение |
| --- | --- |
| backend/ | общий Mail Core, BFF, identity/grants, SQLite |
| frontend/src/ | shared React UI, Web adapter, безопасный reader/composer |
| scripts/devtools/ | постоянный loopback development launcher |
| scripts/preview/ | детерминированные synthetic MIME/CID fixtures |
| tests/, frontend/tests/ | synthetic backend/unit/DOM tests |
| third_party/ | сохранённая атрибуция; не production crypto approval |

[WEB_SETUP](WEB_SETUP.md) · [ARCHITECTURE](ARCHITECTURE.md) · [SOURCE_INVENTORY](SOURCE_INVENTORY.md).

## Проверки

```sh
.venv/bin/python -m pip install -r requirements-web.txt -r requirements-keyring.txt
PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring .venv/bin/python -m pytest -q
.venv/bin/ruff check backend scripts tests
npm ci --prefix frontend
npm test --prefix frontend
npm run typecheck --prefix frontend
npm run build --prefix frontend
git diff --check
```

Optional OS-keyring dependency нужна только части контрактных тестов; сами тесты используют fake/fail backends. Не запускайте стандартный native entrypoint на профиле пользователя; его нет в этом Web-экспорте. Никогда не используйте настоящую почту в automation.

## DOM и воспроизводимые скриншоты

Playwright — отдельный pinned test tool, не production dependency:

```sh
npm install --prefix .test-tools --no-save --ignore-scripts playwright@1.56.1
ln -s ../../.test-tools/node_modules/playwright frontend/node_modules/playwright
node .test-tools/node_modules/playwright/cli.js install chromium firefox
.venv/bin/python -m scripts.preview.generate_fixtures
npm run build --prefix frontend
cd frontend
REQUIRE_M1_BROWSER=1 KUVERT_BROWSER_ENGINE=chromium node --test --test-concurrency=1 tests/kuvert.browser.test.mjs tests/real-read.browser.test.mjs tests/session-renewal.browser.test.mjs tests/reading-layout.browser.test.mjs tests/html-height.browser.test.mjs tests/jury-preview.browser.test.mjs
REQUIRE_M1_BROWSER=1 KUVERT_BROWSER_ENGINE=firefox node --test --test-concurrency=1 tests/reading-layout.browser.test.mjs tests/html-height.browser.test.mjs tests/jury-preview.browser.test.mjs
```

Из frontend можно отдельно запустить `KUVERT_SCREENSHOTS=artifacts/jury REQUIRE_M1_BROWSER=1 node --test --test-name-pattern=K3.1.4 tests/jury-preview.browser.test.mjs`. Кадры появляются только после успешных assertions; переносите PNG в docs/screenshots после визуального/metadata review. Не обрабатывайте изображения, чтобы имитировать функции. Тесты перехватывают synthetic localhost API, без настоящего BFF/IdP/почты.

На Windows допускается установленный Edge (`KUVERT_BROWSER_CHANNEL=msedge`). Node/Playwright запускаются из отдельного TEMP test directory с копией dist/tests/src/helpers.ts, не из пользовательского профиля/Windows-клона. Firefox и Chromium DOM не являются проверкой WebView2 installer.

## Границы проверки

Чистые npm ci/build проверены из экспортированной копии. Свежая offline Python installation BLOCKED из-за отсутствующих pinned wheels; полное provision нового Keycloak runtime NOT RUN. Backend tests запускались в подготовленном окружении с pinned dependencies. Не меняйте pins на latest и не обходите TLS ради зелёного gate. DOM-масштабы проверяются DPR и CSS viewport, эквивалентными100/125/150%; ручной browser UI zoom — отдельная проверка.

Manual Web-check workflow не использует секреты, настоящую почту, deployment или release artifacts; его запуск и результат нужно проверять отдельно, не считать локальные тесты результатом Actions.


Проверенный экспорт: backend705 PASS / 1 SKIP (нет приватного release tag для исторического сравнения), frontend unit62 PASS, Chromium DOM137 PASS, Firefox DOM81 PASS, TypeScript/build/Ruff/relative links PASS. Числа DOM включают повторно регистрируемые общие baseline cases. Native-only entry тест исключён вместе с самим native entry; Web/security assertions сохранены. Screenshots прошли визуальное и PNG metadata review. Новый запуск Actions ещё не проводился. YAML и shell syntax проверены локально; чистое Python/Keycloak provisioning остаётся BLOCKED/NOT RUN, как указано выше.
