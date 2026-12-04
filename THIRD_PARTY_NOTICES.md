# Third-party notices

Лицензии собственного кода и зависимостей различаются. Собственная OSS-лицензия не назначена: [COPYRIGHT](COPYRIGHT.md).

Проверено по local package metadata: React/React DOM18.3.1, Vite6.4.5, @vitejs/plugin-react4.7.0, FastAPI0.141.1, Pydantic2.13.5, pytest9.1.1 и Ruff0.16.6 — MIT; TypeScript5.9.3 — Apache-2.0; Starlette1.6.0, Uvicorn0.52.4, HTTPX0.28.1 и Authlib1.9.10 — BSD-3-Clause; cryptography50.0.2 — Apache-2.0 OR BSD-3-Clause.

Полный dependency tree фиксируют [npm lock](frontend/package-lock.json), [Python pins](requirements.txt), [Web pins](requirements-web.txt). Устанавливаемые upstream packages предоставляют свои полные notices. Этот inventory не заменяет проверку transitive/native SBOM перед binary redistribution.

Tauri/plugins, Python runtime, PyInstaller bootloader exception, OS keyring dependencies, VC/UCRT, WebView2, Keycloak/JVM имеют самостоятельные условия. Их binary redistribution требует отдельного review.

Crypto candidate не включён в production runtime. Для сохранения attribution оставлены полные source notices: [wrapper](third_party/crypto-notices/WRAPPER.txt), [SQLCipher](third_party/crypto-notices/SQLCIPHER.txt), [SQLite](third_party/crypto-notices/SQLITE.txt), [OpenSSL](third_party/crypto-notices/OPENSSL.txt) и [modifications](third_party/crypto-notices/MODIFICATIONS.txt). Это не одобрение неизвестной wheel или installer.

Имена copyright holders в обязательных notices намеренно сохраняются. UI использует системные fonts и source SVG/icons; исходные внешние design references не включены. Synthetic screenshots не доказывают native/binary acceptance.


Этот экспорт — Web source preview: Tauri/PyInstaller/native build и installer не поставляются. Сохранённые crypto notices относятся к атрибуции ранее опубликованных материалов, не к включённому production SQLCipher dependency. Общий код/контрактные тесты могут сохранять optional platform interfaces; runtime-бинарники и Windows SDK не включены.
