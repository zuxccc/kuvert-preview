# Запуск Web

## Что потребуется

Linux или WSL2, Git, Python3.12 с venv/pip, Node/npm, Java21+, официальный архив Keycloak26.8.2. Зависимости зафиксированы в requirements и package-lock. Не заменяйте отсутствующие pins произвольными latest.

## Чистое окружение

```sh
git clone https://github.com/zuxccc/kuvert-preview.git
cd kuvert-preview
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-web.txt
npm ci --prefix frontend
npm run build --prefix frontend
```

Загрузите официальный Keycloak26.8.2 archive с проверкой происхождения. При первой подготовке задайте путь к нему; launcher не скачивает архив автоматически:

```sh
# Только для новой отдельной среды, не смена существующего runtime:
export EM_DEV_ROOT="$HOME/.local/share/kuvert-preview-dev"
export EM_KEYCLOAK_ARCHIVE=/absolute/path/keycloak-26.8.2.tar.gz
./scripts/dev up
```

Launcher сам готовит постоянный loopback runtime, ключи, databases и запускает Keycloak/BFF. Default UI — **https://127.0.0.1:19443**, IdP — **https://127.0.0.1:19444**; точные URL выводятся при запуске. Данные находятся во внешнем persistent directory, не в Git.

Если среда уже создана, сохраняйте её прежний `EM_DEV_ROOT`. Для отдельной новой среды можно явно задать `EM_DEV_ROOT="$HOME/.local/share/kuvert-dev"` до первого запуска. Не меняйте root ради обычного обновления UI и не удаляйте realm/keys/SQLite.

## Локальный TLS и вход

В выбранном runtime root локальный CA находится в `tls/server.pem`. Доверьте **публичный CA certificate** в отдельном development browser/OS trust store для обоих origins; приватные ключи никуда не копировать. Не отключайте TLS verification и не публикуйте runtime directory. Не открывайте BFF в интернет.

Создать аккаунт → username/пароль → native MFA QR на телефоне → recovery codes → вход. Email необязателен и не объявляется verified без проверки. Developer не выдаётся автоматически. Без email delivery восстановление по почте недоступно.

Почта подключается через Настройки → Почтовые аккаунты. Владелец явно выбирает режим/consent и grants. Автоматические тесты не работают с настоящей почтой; реальную отправку выполняет только сам владелец.

## Повторный запуск и остановка

```sh
./scripts/dev up
./scripts/dev status
./scripts/dev doctor
./scripts/dev down
```

`down` сохраняет профиль и данные. После изменения frontend повторите build и штатный restart. Не запускайте несколько экземпляров launcher на один runtime.

## Частые ошибки

- **Нет `.venv`/модуля:** выполните установку requirements в указанном окружении. Для части контрактных тестов нужен optional keyring dependency; сами тесты используют fake/fail backend. Web не требует OS vault.
- **Нет Java/Keycloak:** проверьте Java21+, точную версию и `EM_KEYCLOAK_ARCHIVE`.
- **Сертификат не доверен:** настройте доверие CA для BFF и IdP, не используйте insecure flags.
- **Порт занят/сервис не готов:** `status`/`doctor`; не удаляйте runtime в качестве исправления.
- **Keycloak недоступен:** доступ закрывается безопасно; восстановите сервис и повторите вход.
- **Почта/отправка запрещена:** проверьте consent, grants и policy через UI. Не меняйте recipient/provider/TLS ограничения вручную ради обхода.

Установка frontend с чистого каталога проверялась offline. Полное fresh Python/Keycloak provisioning здесь не объявляется проверенным: для него нужны доступные dependency sources, Java и archive. Это development setup, не инструкция публичного deployment.


HTML viewer и компактный composer доступны после build. При неотвечающей синхронизации приложение проверяет состояние операции, не запускайте повторные запросы вслепую. Изображения HTTPS останутся заблокированными без отдельно согласованного relay; CID PNG/JPEG поддерживаются в пределах лимитов. Это ожидаемые ограничения, не повод отключать CSP.

Для ознакомления без ящика/IdP доступны сохранённые screenshots и synthetic DOM harness: [DEVELOPMENT](DEVELOPMENT.md).
