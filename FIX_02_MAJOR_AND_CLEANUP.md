ВАЖНО: Работай строго в локальной ветке. НЕ делай `git push`.
Руководствуйся `.cursorrules`, `AGENT_RULES.md` и `SELF_AUDIT_PROTOCOL.md`.

ЭТАП 2 из 2 (MAJOR & CLEANUP): Исправление всех существенных дефектов перекрёстного аудита, устранение оставшихся блокировок async, XSS и мёртвого кода.

### 1. Персистентность политик и честные приоритеты каскада (`core/ui_api.py`, `core/orchestrator.py`, `core/config.py`, `static/app.js`)
- В `core/config.py:save_config()` сделай запись `config.yaml` атомарной (временный файл с `pid + uuid` + `os.replace()`).
- В `POST /v1/ui/policies` сохраняй обновлённые политики (`mode`, `active_model`, `architect_model`, `executor_model`, `reviewer_model`, `dlp_enabled`, `compression_enabled`, `air_gapped`, `breakpoint_enabled`, `max_rework_iterations`) в `config.yaml`, чтобы они переживали рестарт.
- В `core/orchestrator.py:query_role_with_fallback` исправь приоритет: явно выбранные пользователем политики (`self.architect_model`, `self.executor_model`, `self.reviewer_model`) должны иметь приоритет над дефолтными значениями `config.cascade.<role>.primary`.
- В `core/config.py:CascadeConfig` убери хардкод недоступных моделей (`claude-3-7-sonnet`, `deepseek-reasoner`, `grok-3`) из дефолтных цепочек фоллбэка; в `_run_cascade_architect` удали мёртвую переменную `rev_model`, а в `_call_executor` запрети принудительную подмену выбранного `coder_target` и выбор embedding-моделей (вроде `nomic-embed-text`) из `ollama_models[0]`.
- В `static/app.js:fetchSystemStatus()` синхронизируй с `/v1/ui/status` все флаги политик (`dlp_enabled`, `compression_enabled`, `air_gapped`, `breakpoint_enabled`, `active_model`, модели ролей DAG), а не только `mode` и `max_rework_iterations`.

### 2. Устранение блокировок `async`, единый прокси и корректный shutdown (`core/providers.py`, `core/auth.py`, `core/drivers/ollama.py`, `main.py`, `core/ui_api.py`, `core/task_planner.py`, `desktop/app.py`, `desktop/tray_app.py`)
- Убери блокирующий `socket.connect_ex` в `detect_proxy()` из hot-path асинхронных запросов (закэшируй результат с TTL и/или вынеси сетевую проверку в `asyncio.to_thread()` / async helper).
- В `core/auth.py` и `desktop/tray_app.py:run_desktop_auth` замени прямые вызовы `detect_proxy()` на `resolve_http_proxy()`. В `core/drivers/ollama.py` приведи создание `httpx.AsyncClient` к единому `build_httpx_client_kwargs()` / `resolve_http_proxy()`.
- В `main.py` и `core/ui_api.py` оберни синхронные вызовы SQLite (`analytics.*`), `scan_all()`, `configure_targets()`, `rollback_target_clean()`, `shutil.rmtree()`, `config_healer` I/O, а также файловый I/O в `core/task_planner.py:StepExecutor.run_step` в `asyncio.to_thread(...)`.
- В `desktop/app.py` и `main.py:app_quit`:
  * убери немедленный `os._exit(0)` до завершения `server_thread` — дожидайся корректного shutdown Uvicorn (`lifespan` / `await engine.close()`) с разумным таймаутом (3–5с);
  * добавь защиту от повторного запуска второго экземпляра на порту `8000` (lock-файл / mutex);
  * в `desktop/tray_app.py:run_desktop_auth` и `core/uninstaller.py` резолвь пути данных через `get_runtime_cwd()` вместо `Path(...).resolve()` / `__file__`.

### 3. Устранение ложных `PASS` и ошибок логики в `core/mesh.py`, `core/audit.py`, `core/mcp_server.py`, `core/task_planner.py`, `core/drivers/*.py`
- **`core/mesh.py`:**
  * в `get_active_key_state` возвращай `None`, если все ключи провайдера в cooldown (`is_healthy == False`), вместо возврата `soonest`;
  * защити чтение/запись `self._index[provider_name]` через `self._lock`;
  * добавь поле `"models"` в словари `_web_pools` в `get_active_accounts()`.
- **`core/audit.py:parse_audit_response`:** при невалидном JSON / ошибке парсинга возвращай явный статус отказа (`"verdict": "REWORK"` / `"ERROR"` с критической ошибкой), а не `"verdict": "PASS"`.
- **`core/mcp_server.py:execute_tool`:** защити разбор аргументов через `arguments = arguments or {}` (на случай `"arguments": null`); в `gemini_deep_analysis` убери хардкод `"gemini-4-neon"` — используй переданную или активную модель.
- **`core/task_planner.py`:** не глуши ошибки `orchestrator.query` в `StepExecutor.run_step` пустой строкой `""` и не подменяй молча сломанный план в `generate_dag` без явной фиксации ошибки.
- **Веб-драйверы (`core/drivers/gemini.py`, `chatgpt.py`, `deepseek.py`, `qwen.py`, `grok.py`):** при таймауте DOM / пустом ответе выбрасывай явное исключение (`TimeoutError`/`RuntimeError`) вместо возврата диагностической строки как успешного ответа. В `gemini.py` фиксируй предыдущий последний ответ перед отправкой промпта и очищай `<model-thoughts>` при извлечении текста.

### 4. Контракты UI↔API, XSS, атомарность и чистка мёртвого кода (`static/app.js`, `main.py`, `core/healer.py`, `core/storage.py`, `core/ide_setup.py`, `core/registry.py`, `core/uninstaller.py`, `desktop/tray_app.py`, `desktop/app.py`)
- В `static/app.js`:
  * `connectIde`, `rollbackIde`, `pingIde`, `fetchIdeIntegrations`: проверяй `res.ok`, `results[0].success` и `d.connected`; в блоке `catch` и при `success === false` / `connected === false` отображай реальную ошибку, а не зелёный статус и не подставляй фиктивный `'connected'` со старым путём;
  * `startRealOrSimulatedExecution`: обрабатывай SSE-чанки с `parsed.error` как ошибку генерации (а не пустой `PASS`);
  * исправь `b.config_file` на `b.original_path` в журнале бэкапов;
  * синхронизируй с бэкендом поля метрик (`rpm_used`/`rpm_limit`/`ewma_ms` из `QuotaMesh`/`list_accounts_masked`, `ttft_ms`/`tokens_saved_pct` из `AnalyticsStorage.get_recent`), чтобы в UI отображались реальные значения или корректный `null`.
- Закрой все найденные XSS: экранируй `data.latest_version` (`checkUpdates`), `m.token` (`runDlpBench`), `ide.id` (`renderIdeTable`) через `escapeHtml()`, а `json_str` в `main.py:render_styled_api_page` — через `html.escape()`.
- В `core/ide_setup.py`: сделай временные файлы с уникальным суффиксом `pid + uuid` и перемещением через `os.replace()`; приведи URL MCP к единому формату с `main.py` и вкладкой «Руководство»; убери дублирование события `status="started"` между `main.py` и `orchestrator.py`.
- Удали мёртвый и legacy-код:
  * первый затенённый `def main()` в `desktop/tray_app.py`;
  * неиспользуемый `find_free_port` в `desktop/app.py`;
  * неиспользуемый импорт `detect_proxy` в `core/browser_session.py`;
  * несуществующие поля `mesh.accounts`, `a.is_active`, `a.supported_models` и пустой `except Exception: pass` в `core/registry.py`;
  * несуществующий `orchestrator_instance.subscriptions` в `core/uninstaller.py`.

### 5. Верификация
- Добавь unit-тесты на: возврат `None` из `QuotaMesh` при полном cooldown, отказ `parse_audit_response` на битом JSON, `arguments: null` в `mcp_server`, экранирование в `render_styled_api_page`, сохранение/загрузку `/v1/ui/policies`, обработку `{"error": ...}` и `fallback_order`.
- Прогони полный `pytest -v`.
- Проведи самопроверку всех изменённых файлов по 7 гейтам `SELF_AUDIT_PROTOCOL.md` и выведи итоговый отчёт (без `git push`).