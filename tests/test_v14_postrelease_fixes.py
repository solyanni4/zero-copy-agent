"""Post-release regression tests for v1.4.0: UI chrome stripping, OPEN-CB batch splitting, and prompt translation."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from core.audit import ValidatorRegistry, ValidationOutcome, deterministic_pre_fix, strip_web_ui_code_chrome
from core.config import AppConfig, PromptTranslationConfig, get_runtime_cwd
from core.mesh import QuotaMesh
from core.pipeline import AutonomousPipeline, _parse_batch_markers, _parse_generated_files, _stage_and_validate_files
from core.prompt_translator import cyrillic_ratio, maybe_translate_prompt, should_translate_prompt


# ---------------------------------------------------------------------------
# 1. Stripping UI chrome (Code snippet / Copy code / Download / bare lang)
# ---------------------------------------------------------------------------


def test_strip_ui_chrome_js_html_css_before_hard_gate(tmp_path: Path):
    js_raw = (
        "=== FILE: src/app.js ===\n"
        "Code snippet\n"
        "Copy code\n"
        "javascript\n"
        "export function init() {\n"
        "  const label = 'Code snippet';\n"
        "  return { action: 'Download', label };\n"
        "}\n"
        "Use code with caution.\n"
        "=== FILE: style.css ===\n"
        "Code snippet\n"
        "css\n"
        "body { margin: 0; background: #04101d; }\n"
        "Download\n"
        "=== FILE: index.html ===\n"
        "Download\n"
        "Copy code\n"
        "html\n"
        "<!doctype html><html><head><link rel=\"stylesheet\" href=\"./style.css\"></head>"
        "<body><script type=\"module\" src=\"./src/app.js\"></script></body></html>\n"
    )
    parsed = _parse_batch_markers(js_raw)
    assert set(parsed.keys()) == {"src/app.js", "style.css", "index.html"}

    # Legitimate identifiers / strings inside file body must stay intact
    assert "const label = 'Code snippet';" in parsed["src/app.js"]
    assert "action: 'Download'" in parsed["src/app.js"]
    assert not parsed["src/app.js"].lstrip().startswith("Code snippet")
    assert not parsed["style.css"].lstrip().startswith(("Code snippet", "css"))
    assert parsed["style.css"].strip() == "body { margin: 0; background: #04101d; }"
    assert parsed["index.html"].lstrip().startswith("<!doctype html>")

    written, results, errs = _stage_and_validate_files(tmp_path, parsed, req_id="ui-chrome-test")
    assert errs == []
    assert set(written) == {"src/app.js", "style.css", "index.html"}
    assert all(not r.is_blocking() for r in results)
    by_file = {r.file: r.outcome for r in results}
    assert by_file["src/app.js"] == ValidationOutcome.PASS
    assert by_file["index.html"] == ValidationOutcome.PASS


def test_single_file_code_snippet_passes_hard_gate_first_pass(tmp_path: Path):
    raw = "Code snippet\nexport function init() {\n  return 42;\n}\n"
    parsed = _parse_generated_files(raw, ["src/main.js"])
    assert set(parsed.keys()) == {"src/main.js"}
    assert parsed["src/main.js"].startswith("export function init()")

    _, _, errs = _stage_and_validate_files(tmp_path, parsed, req_id="single-js")
    assert errs == []
    vr = ValidatorRegistry().validate("src/main.js", parsed["src/main.js"], workspace=tmp_path)
    assert vr.outcome == ValidationOutcome.PASS


def test_strip_web_ui_code_chrome_preserves_markdown():
    md = "Code snippet\n\nDownload\n"
    assert strip_web_ui_code_chrome(md, rel_path="README.md") == md
    assert deterministic_pre_fix(md, rel_path="README.md") == md


# ---------------------------------------------------------------------------
# 2. Automatic per-file local:ollama split on OPEN Circuit Breaker + >8000 batch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_open_circuit_breaker_and_empty_api_splits_oversized_batch_to_local_ollama_in_order(tmp_path: Path):
    local_mesh = QuotaMesh(state_path=tmp_path / "quota_state.json")
    # Put both google:gemini-web and google:aistudio Circuit Breakers into OPEN state (no contour cooldowns needed!)
    local_mesh.record_channel_call(
        "google:gemini-web", model="gemini-4-hydrogen", success=False, trip_immediately=True, base_cooldown_sec=300.0
    )
    local_mesh.record_channel_call(
        "google:aistudio", model="gemini-4-neon", success=False, trip_immediately=True, base_cooldown_sec=300.0
    )

    calls = []

    class _OpenCBOrch:
        execution_policy = SimpleNamespace(profile="web_local", cross_provider_fallback=False)
        ollama = MagicMock()

        async def get_available_models(self):
            return {"gemini-4-hydrogen", "gemini-4-neon", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt, model_id, req_id="", **kwargs):
            calls.append((model_id, len(prompt), req_id, prompt))
            if not str(model_id).startswith("ollama/"):
                raise AssertionError(f"Cloud model called while both web CBs OPEN: {model_id}")
            assert len(prompt) <= 7500
            assert "PROJECT CONTRACT" in prompt
            if "Целевой файл (пиши ТОЛЬКО один этот файл): style.css" in prompt:
                return "body { margin: 0; background: #04101d; }\n"
            if "Целевой файл (пиши ТОЛЬКО один этот файл): src/main.js" in prompt:
                return "export function startAquarium() { return 'ok'; }\n"
            if "Целевой файл (пиши ТОЛЬКО один этот файл): index.html" in prompt:
                return (
                    '<!doctype html><html><head><link rel="stylesheet" href="./style.css"></head>'
                    '<body><script type="module" src="./src/main.js"></script></body></html>\n'
                )
            raise AssertionError(f"Unexpected target in prompt: {prompt[:120]}")

    with patch("core.mesh.mesh", local_mesh):
        pipe = AutonomousPipeline(_OpenCBOrch())
        pipe._available_models = {"gemini-4-hydrogen", "gemini-4-neon", "ollama/qwen2.5-coder:14b"}
        pipe._task_class = "creative_complex"
        pipe._project_contract = "Contract: style.css + src/main.js(startAquarium) -> index.html"
        huge_spec = "Большая 3D спецификация аквариума с физикой воды и освещением. " * 250  # > 15000 chars

        tier, written, errs = await pipe._run_module_batch(
            batch_modules=[
                {"role": "html_shell", "files": ["index.html"], "instructions": "HTML shell"},
                {"role": "styles", "files": ["style.css"], "instructions": "Dark marine styles"},
                {"role": "engine", "files": ["src/main.js"], "instructions": "Export startAquarium"},
            ],
            compressed_spec=huge_spec,
            workspace=tmp_path,
            req_id="pipe-cb-open",
        )

    assert errs == {}
    assert tier == 0
    assert written == ["style.css", "src/main.js", "index.html"]
    assert all(m == "ollama/qwen2.5-coder:14b" and plen <= 7500 for m, plen, _, _ in calls)
    # .css -> .js -> .html order preserved
    prompt_order = [
        "style.css" if "Целевой файл (пиши ТОЛЬКО один этот файл): style.css" in p else (
            "src/main.js" if "Целевой файл (пиши ТОЛЬКО один этот файл): src/main.js" in p else "index.html"
        )
        for _, _, _, p in calls
    ]
    assert prompt_order == ["style.css", "src/main.js", "index.html"]


@pytest.mark.asyncio
async def test_per_file_ollama_refusal_exhaustion_still_surfaces_error(tmp_path: Path):
    from core.drivers.ollama import LocalLLMRefusalError

    local_mesh = QuotaMesh(state_path=tmp_path / "quota_state.json")
    local_mesh.record_channel_call(
        "google:gemini-web", model="gemini-4-hydrogen", success=False, trip_immediately=True, base_cooldown_sec=300.0
    )
    local_mesh.record_channel_call(
        "google:aistudio", model="gemini-4-neon", success=False, trip_immediately=True, base_cooldown_sec=300.0
    )

    class _RefusingOrch:
        execution_policy = SimpleNamespace(profile="web_local", cross_provider_fallback=False)
        ollama = MagicMock()

        async def get_available_models(self):
            return {"ollama/qwen2.5-coder:14b"}

        async def query(self, prompt, model_id, req_id="", **kwargs):
            if str(model_id).startswith("ollama/"):
                raise LocalLLMRefusalError("I'm sorry, I can't assist with that.")
            raise RuntimeError("Все 3 уровня каскада исчерпаны")

    with patch("core.mesh.mesh", local_mesh):
        pipe = AutonomousPipeline(_RefusingOrch())
        pipe._available_models = {"ollama/qwen2.5-coder:14b"}
        pipe._task_class = "routine"
        _, _, errs = await pipe._run_module_batch(
            batch_modules=[{"role": "core", "files": ["app.js"], "instructions": "Build app"}],
            compressed_spec="Spec",
            workspace=tmp_path,
            req_id="pipe-refuse-all",
        )
    assert errs


# ---------------------------------------------------------------------------
# 3. Optional prompt_translation feature flag
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prompt_translation_defaults_disabled_and_is_strict_noop():
    # Both AppConfig default and repository config.yaml keep prompt_translation.enabled=false
    default_cfg = AppConfig()
    assert default_cfg.prompt_translation.enabled is False
    assert default_cfg.prompt_translation.min_chars == 2500

    yaml_doc = yaml.safe_load((get_runtime_cwd() / "config.yaml").read_text(encoding="utf-8"))
    assert yaml_doc["prompt_translation"]["enabled"] is False

    translator_called = []

    async def _fail_if_called(txt: str) -> str:
        translator_called.append(txt)
        return "SHOULD NOT RUN"

    long_ru = ("Создай модуль обработки данных в файле core/pipeline.py для обработки HTTP 429. " * 60)
    res = await maybe_translate_prompt(long_ru, cfg=default_cfg.prompt_translation, translator_fn=_fail_if_called)
    assert res.translated is False
    assert res.text == long_ru
    assert res.original_text == long_ru
    assert translator_called == []


@pytest.mark.asyncio
async def test_prompt_translation_enabled_protects_paths_markers_signatures_json_and_errors():
    cfg = PromptTranslationConfig(enabled=True, min_chars=2500, cyrillic_ratio_threshold=0.25)
    assert should_translate_prompt("короткий текст", cfg) is False

    filler = "Нужно реализовать аккуратную многомодульную обработку состояния сцены и пользовательских событий без задержек. " * 30
    prompt = (
        f"{filler}\n"
        "=== FILE: src/main.js ===\n"
        "Отредактируй C:\\ZCA\\src\\app.js и core/pipeline.py.\n"
        "Функция export function initTank(scene) должна возвращать JSON {\"verdict\": \"APPROVE\", \"status\": 200}.\n"
        "Устрани ошибки SyntaxError и HTTP 429 при вызове `--headless`.\n"
        "```js\nconst keepMe = true;\n```\n"
    )
    assert cyrillic_ratio(prompt) >= 0.25

    seen_protected = []

    async def _fake_translator(protected_text: str) -> str:
        seen_protected.append(protected_text)
        # Translate only Russian prose while leaving __ZCA_PROT_xxxx__ placeholders untouched
        return (
            protected_text
            .replace("Нужно реализовать аккуратную многомодульную обработку состояния сцены и пользовательских событий без задержек.",
                     "Implement clean modular scene state and user event handling without delays.")
            .replace("Отредактируй", "Edit")
            .replace("и", "and")
            .replace("Функция", "Function")
            .replace("должна возвращать JSON", "must return JSON")
            .replace("Устрани ошибки", "Fix errors")
            .replace("при вызове", "when calling")
        )

    res = await maybe_translate_prompt(prompt, cfg=cfg, translator_fn=_fake_translator)
    assert res.translated is True
    assert res.original_text == prompt
    assert len(seen_protected) == 1
    assert "src/main.js" not in seen_protected[0]  # Protected inside placeholder before sending to translator

    # All protected entities restored verbatim
    assert "=== FILE: src/main.js ===" in res.text
    assert "C:\\ZCA\\src\\app.js" in res.text
    assert "core/pipeline.py" in res.text
    assert "export function initTank(scene)" in res.text
    assert '{"verdict": "APPROVE", "status": 200}' in res.text
    assert "SyntaxError" in res.text
    assert "HTTP 429" in res.text
    assert "`--headless`" in res.text
    assert "```js\nconst keepMe = true;\n```" in res.text
    assert "Implement clean modular scene state" in res.text


@pytest.mark.asyncio
async def test_prompt_translation_rolls_back_on_corrupted_placeholder():
    cfg = PromptTranslationConfig(enabled=True, min_chars=2500)
    prompt = ("Отредактируй файл src/main.js и исправь ошибку SyntaxError. " * 60)

    async def _bad_translator(protected_text: str) -> str:
        return "Translated text that dropped all placeholders!"

    res = await maybe_translate_prompt(prompt, cfg=cfg, translator_fn=_bad_translator)
    assert res.translated is False
    assert res.reason == "placeholder_corruption_rollback"
    assert res.text == prompt
