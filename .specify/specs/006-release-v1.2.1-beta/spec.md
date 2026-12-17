# Feature Specification: Релиз v1.2.1-beta — стабильность CDP, ротация пула, thinking-бюджет и Model Probe

**Feature Branch:** `006-release-v1.2.1-beta`  
**Created:** 2026-11-29  
**Status:** Implementing  

## Requirements

1. **Версия `v1.2.1-beta`:** обновление `__version__` и баннеров запуска/UI.
2. **Таймауты и устойчивость CDP (`core/pipeline.py`, `core/browser_launcher.py`, `core/orchestrator.py`):**
   - Ограничение таймаута декомпозиции (`decompose`) до 45–60с (`ZCA_DECOMPOSE_TIMEOUT_S`, дефолт `55`).
   - При таймауте/критической ошибке CDP — принудительный сброс зависшего процесса браузера (`force_reset`), освобождение порта `9222`, сброс статуса в `ActivityTracker` и немедленный cooldown проблемного веб-контура на текущем шаге без повторного 5-минутного захода.
   - Облегчённый чистый профиль Chrome и опциональная подгрузка `--load-extension`.
3. **Ротация аккаунтов и `/api/health`:** отображение пропущенных `AQ.*` токенов и статуса ротации пула.
4. **Бюджет токенов для thinking-моделей (`deepseek-r1:*`):** автоматическое расширение `num_predict`/`max_tokens` (минимум 1024) сверх `<think>...</think>`, чтобы исключить `EMPTY`.
5. **Встроенный `Model Probe`:** эндпоинт `/v1/ui/probe` с классификацией `OK` / `TIMEOUT` / `EMPTY` / `SKIP` / `OFFLINE`.
