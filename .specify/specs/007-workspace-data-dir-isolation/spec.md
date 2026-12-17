# Feature Specification: Изолированная рабочая директория (`--data-dir` / `--workspace` / `ZCA_DATA_DIR`)

**Feature Branch:** `007-workspace-data-dir-isolation`  
**Created:** 2026-11-29  
**Status:** Implementing  

## Requirements

1. **CLI-флаги и переменная окружения:**
   - Поддержка CLI-флагов `--data-dir` и `--workspace` в точках входа (`desktop/app.py`, `main.py`), устанавливающих `ZCA_DATA_DIR` до инициализации подсистем.
   - Приведение всех путей (`config.yaml`, `subscriptions.yaml`, `quota_state.json`, `browser_profile/`, `zero-copy-agent.log`, `analytics.db`) к корню выбранной директории.
2. **Чистый старт в пустой папке:**
   - Если в выбранной папке нет конфига/профиля, создаётся чистое изолированное состояние внутри неё без копирования старых сессий или конфигов из глобального каталога пользователя (`~/.zero-copy-agent`, `%LOCALAPPDATA%\zero-copy-agent`).
   - Доступ к локальному Ollama (`127.0.0.1:11434`) остаётся нетронутым.
3. **Тесты и сборка:**
   - Юнит-тест на изоляцию путей и чистую инициализацию в пустой временной папке, прогон `pytest -v` и пересборка `dist\zero-copy-agent.exe`.
