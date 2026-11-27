# Протокол самопроверки и анти-галлюцинаций (`zero-copy-agent`)

Обязательный pre-flight чеклист (7 гейтов) перед завершением любой правки кода в `zero-copy-agent`. Если хотя бы один гейт не пройден — проблема исправляется до финального ответа. Машинный свод триггеров для локального аудитора хранится в [server_code_audit_rules.yaml](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/server_code_audit_rules.yaml).

---

## 1. Anti-Phantom Gate (`R01_PHANTOM_SYMBOLS`)
- Для каждого использованного имени класса, функции или константы (`Path`, `HAS_*`, драйверы, хелперы) проверяй наличие реального импорта или определения в шапке файла.
- Для каждого `self.<attr>`, `getattr(obj, "...")`, `hasattr(obj, "...")` найди точное место присваивания в `__init__` или Pydantic-модели.
- Запрещено оставлять устаревшие или несуществующие поля (`cascade_architect_model`, `mesh.accounts`, `HAS_PYPERCLIP` и т.п.) под `getattr(...)` или `try/except`.

## 2. No Silent Fake Success Gate (`R03_SILENT_FAKE_SUCCESS`)
- Никогда не возвращай `PASS`, `True`, `MockDriver`, пустую строку или диагностический текст из блока `except` или по таймауту как нормальный ответ — выбрасывай явное исключение или структурированную ошибку.
- Учёт успеха в метриках и пулах (`record_success`, `record_web_success`) допускается **только после** фактического успешного завершения сетевого/драйверного вызова.
- В веб-интерфейсе блок `catch` и ответы с `success: false`, `connected: false` или `"error"` обязаны переводить элемент в статус ошибки, а не `connected` / `PASS`.

## 3. Deep Async Gate (`R02_ASYNC_DEADLOCK_AND_BLOCKING`)
- Проверяй не только саму функцию `async def`, но и граф вызовов на 1–2 уровня глубже: запрещены `subprocess.run`, `urllib`, `socket`, `sqlite3`, `shutil`, `read_text`/`write_text`, `time.sleep` в event loop без `await asyncio.to_thread(...)`.
- Перед взятием `asyncio.Lock` проследи все внутренние `await`-вызовы внутри блока `async with lock:` — ни один вызываемый метод не должен повторно захватывать тот же lock (для внутренних вызовов выделяй `*_unlocked()`).

## 4. Symmetry Gate (`R06_SYMMETRY_AND_PERSISTENCE`)
- При правке одного пути синхронно обновляй парный:
  - `query()` ↔ `query_stream()` (включая DLP-восстановление `shield.restore` как для `content`, так и для `tool_calls`, проверку `air_gapped`, `return` после `yield`-цикла);
  - сохранение политик/настроек (`POST`) ↔ чтение (`GET` / `__init__`) ↔ запись на диск;
  - обновление всех ролей в UI (`planner` / `architect`, `coder` / `executor`, `reviewer` / `auditor`) и `mode`.

## 5. Contract Gate (`R05_UI_API_CONTRACT_DRIFT`)
- При правке любого эндпоинта FastAPI или `fetch()` в `static/app.js` побуквенно сверяй:
  - ключи `JSON.stringify(...)` ↔ поля Pydantic-модели и обработчика (например `fallback_order`, а не `fallback`);
  - ключи JSON/SSE ответа бэкенда ↔ ключи, которые читает JS (включая ветку ошибки и пустой/частичный патч).

## 6. Security & Route Gate (`R04_ROUTE_AND_AIRGAP_BREACH`, `R07_PROXY_SECURITY_WINDOWS`)
- Во всех ветках `except` и фоллбэков проверяй `self.air_gapped`: при `air_gapped=True` строго запрещён любой выход в облачные API или браузерные веб-сессии.
- Никогда не подменяй модель на `gemini-advanced`/Ollama и не отправляй `model_id` одного провайдера в API другого провайдера при переборе ключей.
- Каждая подстановка `${...}` в `innerHTML` (и каждая переменная в HTML-ответах Python) обязана проходить через `escapeHtml()` / `html.escape()`.

## 7. Proxy, Path & Atomic Lifecycle Gate (`R07_PROXY_SECURITY_WINDOWS`)
- Все HTTP-прокси (API и Playwright) разрешаются строго через единую функцию `resolve_http_proxy()`; прямые вызовы `detect_proxy()` и передача строковых режимов (`"direct"`, `"auto"`, `"none"`, `""`) в `httpx` запрещены.
- Все пути профилей, конфигов и логов в desktop/frozen-режиме резолвятся через `get_runtime_cwd()`.
- Запись конфигов и планов выполняется атомарно (`pid + uuid` временный файл + `os.replace` + очистка в `finally`), без преждевременного `os._exit(0)` до завершения shutdown.
