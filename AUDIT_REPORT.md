# Отчёт аудита кодовой базы zero-copy-agent v1.2.0

Я провела полный статический аудит обновлённой кодовой базы `zero-copy-agent` без внесения правок (`main.py`, `core/`, `static/`, `desktop/`).

> [!WARNING]
> Вызов MCP-инструмента `zero-copy-agent` (`gemini_deep_analysis` на `http://127.0.0.1:8000/mcp`) вернул отказ соединения (локальный шлюз ZCA сейчас не запущен на порту 8000). По регламенту отказоустойчивости я выполнила аудит и перекрёстную проверку автономно напрямую по исходному коду и [AGENT_RULES.md](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/AGENT_RULES.md) / [.cursorrules](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/.cursorrules).
> Отдельно фиксирую: директория `chrome_extension/` в репозитории `zero-copy-agent v1.2.0` отсутствует.

Ниже приведены найденные дефекты строго в заданном формате и ответы на 4 контрольных вопроса.

---

### Критические ошибки (Critical)

- **[Severity: Critical]** [`desktop/tray_app.py:copy_mcp_url_to_clipboard` (`L264-L284`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/desktop/tray_app.py#L264-L284)
- **Суть проблемы:** При копировании MCP URL из меню трея проверяется `if HAS_PYPERCLIP:` и вызывается `pyperclip.copy(mcp_url)`, однако ни `HAS_PYPERCLIP`, ни модуль `pyperclip` в области видимости [desktop/tray_app.py](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/desktop/tray_app.py) не определены и не импортированы. Любой клик по пункту копирования MCP URL в десктопном трее упадёт с `NameError`.
- **Тип ошибки:** фантомный метод/атрибут.

- **[Severity: Critical]** [`core/orchestrator.py:HybridOrchestrator.plan_and_execute_task` (`L1483-L1504`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L1483-L1504)
- **Суть проблемы:** В `run_dag_pipeline(...)` передаются несуществующие атрибуты `getattr(self, "cascade_architect_model", "gemini-4-neon")`, `getattr(self, "cascade_executor_model", "ollama/qwen2.5-coder:14b")` и `getattr(self, "cascade_reviewer_model", "gemini-4-neon")`. И конструктор [`HybridOrchestrator.__init__`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L69-L72), и эндпоинты [`api_save_orchestration_config`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/main.py#L751-L774) / [`update_ui_policies`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/ui_api.py#L171-L176) пишут модели в `architect_model`, `executor_model`, `reviewer_model`. Из-за фантомных имён `cascade_*` инструмент планирования всегда молча игнорирует выбранные пользователем модели и сваливается в захардкоженные дефолты.
- **Тип ошибки:** фантомный метод/атрибут.

- **[Severity: Critical]** [`core/orchestrator.py:HybridOrchestrator._query_model_stream` (`L1159-L1163`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L1159-L1163)
- **Суть проблемы:** После цикла `async for chunk in self.browser_engine.query_stream(prompt, resolved_id):` отсутствует оператор `return`. Управление проваливается в следующий цикл `self.browser_engine.query_stream(prompt, model_id)` (`L1162-L1163`), из-за чего потоковый запрос в браузерный движок выполняется дважды подряд и дублирует весь ответ в поток.
- **Тип ошибки:** логика маршрутизации.

- **[Severity: Critical]** [`core/orchestrator.py:query`, `query_stream`, `_query_model`, `_query_model_stream` (`L751-L765`, `L963-L975`, `L1101-L1108`, `L1151-L1157`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L751-L765)
- **Суть проблемы:** При ошибке явно выбранной локальной модели Ollama методы `query` (`L751-L765`) и `query_stream` (`L963-L975`) молча подменяют маршрут на облачный браузер `self.browser_engine.query(..., "gemini-advanced")` (`provider="google"`, `Chrome Bridge`), даже без повторной проверки `self.air_gapped` и вместо явного возврата ошибки. Кроме того, `_query_model` (`L1101-L1108`) и `_query_model_stream` (`L1151-L1157`) при отсутствии ключа целевого провайдера перебирают `global_order` и отправляют чужой `resolved_id` (например, `claude-3-7-sonnet` или `gemini-4-neon`) в произвольного постороннего провайдера `p`.
- **Тип ошибки:** логика маршрутизации.

- **[Severity: Critical]** [`core/browser_session.py:BrowserSessionEngine.query`, `query_stream` (`L329-L409`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/browser_session.py#L329-L409)
- **Суть проблемы:** При отсутствии подходящего `target_acc`, неготовности профиля (`not ready`), потере авторизации или любом исключении драйвера обе функции молча отдают сгенерированную заглушку `self.mock_driver.send_prompt(prompt)` / `send_prompt_stream(prompt)` вместо явной ошибки. Дополнительно:
  1) определение провайдера на `L342` и `L383` проверяет только `"chatgpt"` и `"claude"`, отправляя `deepseek`, `qwen` и `grok` в статистику `"gemini"`;
  2) `mesh.record_web_success(prov, target_acc)` (`L350`, `L391`) вызывается до реального `driver.send_prompt(prompt)`, поэтому провал генерации или таймаут DOM всё равно засчитывается в пул как успех.
- **Тип ошибки:** логика маршрутизации.

- **[Severity: Critical]** [`static/app.js:saveOrchestrationForm` (`L2115-L2131`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/static/app.js#L2115-L2131) и [`core/config.py:RoleConfig` (`L78-L80`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/config.py#L78-L80) / [`main.py:api_save_orchestration_config` (`L760-L774`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/main.py#L760-L774)
- **Суть проблемы:** Форма настроек оркестрации отправляет объекты ролей `planner: { primary: arch, fallback: [] }`, `coder: { primary: coder, fallback: [] }`, `reviewer: { primary: reviewer, fallback: [] }`. Бэкенд-модель `RoleConfig` ожидает поле `fallback_order`, а не `fallback`. Из-за этого `RoleConfig(**payload["planner"])` игнорирует `fallback` и при каждом сохранении из UI затирает настроенные `fallback_order` ролей пустым списком `[]`. Кроме того, `saveOrchestrationForm` обновляет только `state.dagStages[0]` и `[1]`, забывая `state.dagStages[3].model = reviewer`.
- **Тип ошибки:** рассинхрон контракта UI↔API.

---

### Существенные ошибки (Major)

- **[Severity: Major]** [`core/ui_api.py:update_ui_policies` (`L150-L192`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/ui_api.py#L150-L192) и [`core/orchestrator.py:query_role_with_fallback`, `_run_cascade_architect` (`L1179-L1190`, `L1254-L1315`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L1179-L1190)
- **Суть проблемы:**
  1) `POST /v1/ui/policies` меняет `mode`, `architect_model`, `executor_model`, `reviewer_model` только в памяти экземпляра `orchestrator` и не сохраняет политики в `config.yaml` — при рестарте всё сбрасывается.
  2) `query_role_with_fallback` (`L1180-L1190`) сначала берёт `role_cfg.primary` из `config.cascade.planner`/`coder`/`reviewer` (по умолчанию в `core/config.py:93-110` это `gemini-4-neon` и `qwen2.5-coder:14b`), и только если оно пустое, смотрит на `self.architect_model`/`self.reviewer_model`. Из-за этого выбор моделей через `/v1/ui/policies` игнорируется при планировании и аудите каскада.
  3) В `_run_cascade_architect` переменная `rev_model` (`L1255`) мёртвая, а `_call_executor` (`L1293-L1314`) при отсутствии `coder_target` самовольно подставляет `ollama_models[0]`, `ollama/default` или сваливается в пул `coder` и планировщика `used_arch`.
- **Тип ошибки:** логика маршрутизации.

- **[Severity: Major]** [`core/ui_api.py:get_ui_system_status`, `get_dlp_audit_logs`, `get_system_history` (`L50-L78`, `L253-L284`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/ui_api.py#L50-L78) и [`main.py` (`L425`, `L465`, `L572`, `L610`, `L651`, `L656`, `L674`, `L970`, `L1200`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/main.py#L648-L675)
- **Суть проблемы:** Внутри `async def` обработчиков FastAPI напрямую вызывается тяжёлый синхронный ввод-вывод без `asyncio.to_thread`:
  - `get_hardware_profile()` ([`core/hardware.py:39-179`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/hardware.py#L39-L179)) выполняет до 6 синхронных `subprocess.run(..., timeout=3..4)` (PowerShell/`nvidia-smi`) и `urllib.request` внутри `/v1/ui/status` (`L59`, вызывается UI каждые 4 секунды) и `/v1/system/hardware` (`L674`).
  - Синхронные SQLite-запросы (`analytics.get_summary()`, `get_recent()`, `get_recent_events()`) вызываются прямо в event loop (`core/ui_api.py:64, 256, 280`; `main.py:425, 465, 572, 610, 1167`).
  - Синхронные `scan_all()`, `configure_targets()`, `shutil.rmtree()` в `main.py:651, 656, 970, 1200` и синхронные файловые операции (`read_text`/`write_text`/`shutil.copy2`) внутри `async def StepExecutor.run_step` ([`core/task_planner.py:492, 529`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/task_planner.py#L489-L534)).
  Это замораживает asyncio event loop, SSE-стримы и параллельные запросы.
- **Тип ошибки:** утечка/блокировка async.

- **[Severity: Major]** [`static/app.js:connectIde`, `rollbackIde`, `pingIde`, `fetchIdeIntegrations` (`L1581-L1609`, `L1682-L1719`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/static/app.js#L1682-L1719)
- **Суть проблемы:**
  - `connectIde(id)` (`L1682-L1694`) не проверяет ни `res.ok`, ни `d.results[0].success`, читает несуществующее верхнеуровневое поле `d.message` (`main.py:657-660` возвращает `{"status": "ok", "results": [...]}`) и принудительно выставляет статус `'connected'` даже при ошибке сети в `catch`.
  - `pingIde(id)` (`L1710-L1719`) игнорирует поля `d.connected === false` и `d.status === 'error'` из [`main.py:api_test_integration`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/main.py#L812-L816) и всегда показывает зелёный баннер `'шлюз отвечает'` (а в `catch` уверяет, что `'шлюз 127.0.0.1:8000/mcp активен'`).
  - `fetchIdeIntegrations()` (`L1599-L1609`) при недоступности `/v1/integrations/scan` подсовывает фиктивные `'connected'` строки со старым путём `'~/.antigravity/mcp_servers.json'`.
- **Тип ошибки:** рассинхрон контракта UI↔API.

- **[Severity: Major]** [`static/app.js:fetchAccountsAndModels`, `fetchRealHistoryIntoTraces`, `fetchSystemStatus`, `onGlobalModelChange` (`L128-L138`, `L966-L968`, `L1780-L1795`, `L1962-L1964`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/static/app.js#L960-L972)
- **Суть проблемы:** UI ожидает поля и синхронизацию, которых не отдаёт бэкенд:
  - `fetchAccountsAndModels` (`L966-L968`) читает `acc.rpm_used`, `acc.rpm_limit`, `acc.ewma_ms`, которые [`ConfigHealer.list_accounts_masked`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/healer.py#L465-L493) никогда не возвращает.
  - `fetchRealHistoryIntoTraces` (`L1962-L1964`) читает `h.ttft_ms` и `h.tokens_saved_pct`, которых нет в SQLite-выборке [`AnalyticsStorage.get_recent`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/storage.py#L215-L226) — в таблице трасс всегда `'—'`.
  - `fetchSystemStatus` (`L1780-L1795`) синхронизирует с `/v1/ui/status` только `mode` и `max_rework_iterations`, игнорируя `dlp_enabled`, `compression_enabled`, `air_gapped`, `breakpoint_enabled` и `active_model`. А `onGlobalModelChange` (`L128-L138`) обновляет только `active_model`, не затрагивая роли каскада на бэкенде.
- **Тип ошибки:** рассинхрон контракта UI↔API.

- **[Severity: Major]** [`static/app.js:checkUpdates`, `runDlpBench` (`L336`, `L1475`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/static/app.js#L1470-L1483)
- **Суть проблемы:** Значения из JSON-ответов сервера `${data.latest_version}` (`L336`) и `${m.token}` (`L1475`) вставляются в DOM через `innerHTML` без `escapeHtml(...)` (причём в `L1471` `sanitized` экранирован, но подстановка `m.token` снова вставляет сырую строку), что создаёт риск поломки разметки и DOM-XSS при нестандартных ответах API.
- **Тип ошибки:** рассинхрон контракта UI↔API.

- **[Severity: Major]** [`core/mesh.py:QuotaMesh.get_active_key_state`, `get_active_accounts` (`L139-L170`, `L256-L288`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/mesh.py#L139-L170)
- **Суть проблемы:**
  1) Когда все ключи провайдера в пуле ушли в cooldown по `429`/`402`, `get_active_key_state` (`L163-L165`) всё равно возвращает `soonest` (`is_healthy == False`) вместо `None`, из-за чего оркестратор (`L694-L695`) продолжает слать запросы в заблокированный пул. Чтение/запись `self._index[provider_name]` в `L153-L159` идёт без `self._lock`.
  2) Для веб-сессий `_web_pools` в `get_active_accounts()` (`L276-L287`) словари создаются без поля `"models"`, из-за чего [`ModelRegistry.check_providers`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/registry.py#L184-L200) видит пустой `acc_models` и добавляет в `mesh_models` дефолтные списки API-моделей.
- **Тип ошибки:** логика маршрутизации.

- **[Severity: Major]** [`core/audit.py:ArchitectAudit.parse_audit_response` (`L283-L295`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/audit.py#L283-L295)
- **Суть проблемы:** В ветке `except Exception` (когда аудитор прислал невалидный JSON и даже без текста `"PASS"`) метод всё равно возвращает `"verdict": "PASS"` с уровнем проблемы `"warning"`. В [`HybridOrchestrator._run_cascade_architect`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L1387) условие `verdict == "PASS" and not critical_issues` срабатывает как успешное прохождение аудита, маскируя сломанный ответ ревьюера.
- **Тип ошибки:** логика маршрутизации.

- **[Severity: Major]** [`core/mcp_server.py:execute_tool` (`L137-L220`, `L275`, `L290-L294`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/mcp_server.py#L137-L220)
- **Суть проблемы:** Если MCP-клиент передаст JSON-RPC с `"arguments": null`, `arguments.get(...)` в `cascade_architect`, `local_gpu_code`, `gemini_deep_analysis`, `compress_code_context` и `plan_and_execute_task` упадёт с `AttributeError` (нужен `arguments or {}`). Кроме того, `gemini_deep_analysis` (`L211`, `L218`) жёстко прибивает модель `"gemini-4-neon"` в обход настроек режима и выбранной модели.
- **Тип ошибки:** логика маршрутизации.

- **[Severity: Major]** [`core/task_planner.py:DAGPlanner.generate_dag`, `StepExecutor.run_step` (`L246-L260`, `L470-L476`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/task_planner.py#L246-L260)
- **Суть проблемы:** Скрытое глотание ошибок внутри `try/except`: в `generate_dag` (`L255-L260`) сбой запроса или парсинга архитектора молча подменяет план шаблонным `_generate_fallback_dag`, а в `run_step` (`L471-L475`) исключение `orchestrator.query` глушится с `response_code = ""` вместо проброса или фиксации реальной причины ошибки модели.
- **Тип ошибки:** логика маршрутизации.

- **[Severity: Major]** [`core/drivers/gemini.py:L143`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/drivers/gemini.py#L143), [`chatgpt.py:L149`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/drivers/chatgpt.py#L149), [`deepseek.py:L165`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/drivers/deepseek.py#L165), [`qwen.py:L163`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/drivers/qwen.py#L163), [`grok.py:L162`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/drivers/grok.py#L162)
- **Суть проблемы:** При таймауте ожидания DOM (60–90 с) и пустом тексте ответа веб-драйверы возвращают диагностическую строку `"[zero-copy-agent] Ответ от ... получен, но не удалось извлечь DOM разметку."` как нормальный `str`, а не исключение. Оркестратор и клиенты `/v1/chat/completions` принимают эту строку за успешный ответ модели (`status="done"`).
- **Тип ошибки:** логика маршрутизации.

- **[Severity: Major]** [`core/auth.py:L49, L164`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/auth.py#L49) и [`desktop/tray_app.py:run_desktop_auth` (`L135-L140`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/desktop/tray_app.py#L133-L140)
- **Суть проблемы:** В обход правила единой резолюции прокси `resolve_http_proxy()` вызывается напрямую `detect_proxy()`. В `desktop/tray_app.py:137` каталог профиля также резолвится через `Path(config.browser.user_data_dir).resolve()` вместо `get_runtime_cwd()`, из-за чего в frozen-сборке профиль создаётся не в каталоге запуска приложения.
- **Тип ошибки:** прокси/сеть.

---

### Незначительные ошибки и мёртвый код (Minor)

- **[Severity: Minor]** [`core/registry.py:ModelRegistry.check_providers` (`L165-L171`, `L184`, `L201-L219`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/registry.py#L165-L219)
- **Суть проблемы:** Внутри `try/except` остались ветки обращения к несуществующим на `QuotaMesh` и словарях атрибутам/полям `getattr(mesh, "accounts", [])`, `getattr(a, "is_active", True)` и `getattr(a, "supported_models", [])`, а возможная ошибка `config_healer.load_or_create()` в строках `L201-L219` тихо гасится пустым `except Exception: pass`.
- **Тип ошибки:** фантомный метод/атрибут.

- **[Severity: Minor]** [`desktop/tray_app.py:main` (`L396-L421`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/desktop/tray_app.py#L396-L421)
- **Суть проблемы:** Первое определение `def main()` (`L396-L417`, разбор `--help`, `--version`, `--auth`) полностью перекрыто повторным `def main()` на строке `L419` и никогда не выполняется.
- **Тип ошибки:** мёртвый код.

- **[Severity: Minor]** [`core/uninstaller.py:clean_uninstall_system` (`L79-L99`)](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/uninstaller.py#L79-L101)
- **Суть проблемы:** В `L93-L95` проверяется несуществующий у `HybridOrchestrator` атрибут `orchestrator_instance.subscriptions` (мёртвая ветка, защищена `hasattr`, из-за чего всегда идёт в `else: mesh.clear()`). Также пути `subscriptions.yaml` (`L79-L83`) проверяют `Path(__file__).resolve().parent.parent` вместо `get_runtime_cwd()`.
- **Тип ошибки:** мёртвый код.

- **[Severity: Minor]** [`core/browser_session.py:L15`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/browser_session.py#L15)
- **Суть проблемы:** Неиспользуемый импорт `detect_proxy` (`from core.providers import detect_proxy, resolve_http_proxy`).
- **Тип ошибки:** мёртвый код.

---

### Ответы на 4 обязательные проверки

1. **Фантомные методы и атрибуты, спрятанные в `try/except` или условных вызовах:**
   - **Да, найдены:** `cascade_architect_model` / `cascade_executor_model` / `cascade_reviewer_model` в [`core/orchestrator.py:1501-1503`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L1501-L1503); `HAS_PYPERCLIP` / `pyperclip` в [`desktop/tray_app.py:267-268`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/desktop/tray_app.py#L267-L268) (без `try/except`, падает напрямую); legacy-атрибуты `mesh.accounts`, `a.is_active`, `a.supported_models` внутри `try/except` в [`core/registry.py:169-170, 184`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/registry.py#L165-L185); фантомный `orchestrator_instance.subscriptions` в [`core/uninstaller.py:93-95`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/uninstaller.py#L93-L95).

2. **Совпадение полей JSON между `static/app.js` и FastAPI:**
   - **Есть критичные и существенные расхождения:**
     - `saveOrchestrationForm` (`fallback`) ↔ `RoleConfig` (`fallback_order`) затирает цепочки ролей.
     - `connectIde` / `pingIde` игнорируют реальную структуру ответов `/v1/integrations/apply/{id}` (`results[].success`) и `/v1/integrations/test/{id}` (`connected`, `status: "error"`).
     - `fetchAccountsAndModels` ожидает `rpm_used`, `rpm_limit`, `ewma_ms` (нет в `list_accounts_masked`); `fetchRealHistoryIntoTraces` ожидает `ttft_ms`, `tokens_saved_pct` (нет в `AnalyticsStorage.get_recent`).
     - `fetchSystemStatus` не синхронизирует флаги `dlp_enabled`, `compression_enabled`, `air_gapped`, `breakpoint_enabled`, `active_model`, а `POST /v1/ui/policies` не сохраняет их на диск.

3. **Синхронные блокировки в `async def` и сырые строки `"direct"`/`"auto"` в `httpx`:**
   - **Блокировки в `async def` есть:** `get_hardware_profile()` (до 6 синхронных `subprocess.run` и `urllib.request`), прямые вызовы `sqlite3` (`analytics.*`), `scan_all()`, `configure_targets()`, `shutil.rmtree()` и файловый I/O в `StepExecutor.run_step` (подробно указаны выше).
   - **Сырых строк `"direct"`/`"auto"` в `httpx` не найдено:** все клиенты `httpx.Client` / `httpx.AsyncClient` в `core/providers.py`, `core/orchestrator.py` и `main.py` используют `build_httpx_client_kwargs(...)` с `resolve_http_proxy()`, а `core/drivers/ollama.py` и `core/ide_setup.py` задают только `trust_env`. Нарушение правила единого прокси остаётся в [`core/auth.py:49, 164`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/auth.py#L49) и [`desktop/tray_app.py:139`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/desktop/tray_app.py#L139), где вызывается `detect_proxy()` вместо `resolve_http_proxy()`.

4. **Скрытые подмены выбранной модели / фоллбэки вопреки маршруту:**
   - **Да, найдены:**
     - `Ollama -> gemini-advanced` при сбое локальной модели ([`core/orchestrator.py:751-765, 963-975`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L751-L765));
     - перебор `global_order` в `_query_model` и `_query_model_stream` с отправкой чужого `model_id` постороннему API-провайдеру ([`core/orchestrator.py:1101-1108, 1151-1157`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L1101-L1108));
     - приоритет `config.cascade.<role>.primary` над обновлёнными политиками `/v1/ui/policies` ([`core/orchestrator.py:1182-1190`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L1182-L1190));
     - подмена на `MockDriver` при любой проблеме браузерной сессии ([`core/browser_session.py:331-409`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/browser_session.py#L331-L409));
     - жёсткий выбор `"gemini-4-neon"` в `gemini_deep_analysis` ([`core/mcp_server.py:211`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/mcp_server.py#L211)) и через `cascade_*` в `plan_and_execute_task` ([`core/orchestrator.py:1501-1503`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/orchestrator.py#L1501-L1503));
     - маскировка сломанного ответа аудитора под `PASS` ([`core/audit.py:289`](file:///C:/ZCA/zero-copy-agent-1.2.0/zero-copy-agent-1.2.0/core/audit.py#L289)).
