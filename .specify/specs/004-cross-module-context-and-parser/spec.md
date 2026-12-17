# Feature Specification: Сквозной контекст модулей и устойчивый парсер кода

**Feature Branch:** `004-cross-module-context-and-parser`  
**Created:** 2026-11-29  
**Status:** Implementing  

## Requirements

1. **Устойчивый парсинг кода модулей (`core/audit.py`, `core/pipeline.py`):**
   - Поддержка незакрытых markdown fenced-блоков (```` ```lang ... ```` без закрывающих ```` ``` ````).
   - Распознавание сырого исходного кода без тройных бэктиков по языковым маркерам (`import`, `export`, `function`, `class`, `const`, `<!doctype`, `def`) с последующей обязательной проверкой через `run_local_hard_gate()`.
2. **Обогащённый контекст модулей и контрактов (`_summarize_existing_files()`):**
   - Передача реальных сигнатур функций/методов/конструкторов и строк `import`/`export` вместо голых имён символов.
3. **Сохранение сквозного контекста при реворке и `-force`:**
   - При реворке файла передача актуального содержимого `target_file` с диска.
   - В `force_prompt` сохранение `existing_ctx`, `external_feedback` и `quality_rubric`.
