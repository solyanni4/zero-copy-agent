"""Unit tests for the resilient 3-tier routing cascade (Web-first -> 5-key API pool -> Local GPU) and pipeline rework resilience."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.mesh import QuotaMesh, is_valid_google_api_key
from core.orchestrator import HybridOrchestrator
from core.pipeline import AutonomousPipeline


def test_aq_token_accepted_and_placeholder_filtered_out_of_google_mesh_pool():
    assert is_valid_google_api_key("AQ.Ab8RN6abcdef12345", protocol="gemini", provider="gemini") is True
    assert is_valid_google_api_key("AIzaSyValidKey12345", protocol="gemini", provider="gemini") is True
    assert is_valid_google_api_key("AQ.SomeOtherToken", protocol="openai_compatible", provider="custom") is True
    assert is_valid_google_api_key("ab", protocol="gemini", provider="gemini") is False
    assert is_valid_google_api_key("your-api-key", protocol="gemini", provider="gemini") is False

    qm = QuotaMesh()
    accounts = [
        SimpleNamespace(
            id="good-aq",
            provider="gemini",
            auth_type="api_key",
            api_key="AQ.Ab8RN6validToken123",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[SimpleNamespace(id="gemini-3.8-flash", status="active")],
        ),
        SimpleNamespace(
            id="good-aiza",
            provider="gemini",
            auth_type="api_key",
            api_key="AIzaSyGoodKey999",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[SimpleNamespace(id="gemini-3.8-flash", status="active")],
        ),
        SimpleNamespace(
            id="bad-short",
            provider="gemini",
            auth_type="api_key",
            api_key="abc",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[SimpleNamespace(id="gemini-3.8-flash", status="active")],
        ),
    ]
    qm.sync_active_accounts(accounts)
    gemini_pool = qm._pools.get("gemini", [])
    assert len(gemini_pool) == 2
    assert {s.key for s in gemini_pool} == {"AQ.Ab8RN6validToken123", "AIzaSyGoodKey999"}


@pytest.mark.asyncio
async def test_three_tier_cascade_web_first_with_autolaunch(monkeypatch):
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.air_gapped = False

    launched = []

    async def _fake_launch():
        launched.append(True)
        orch.browser_engine.is_ready = True
        return True

    monkeypatch.setattr("core.browser_launcher.browser_launcher.ensure_background_running", _fake_launch)

    orch.browser_engine = MagicMock()
    orch.browser_engine.is_ready = False

    async def _fake_web_query(prompt: str, model_id: str) -> str:
        assert model_id == "gemini-4-neon"
        return "Web response OK"

    orch.browser_engine.query = _fake_web_query

    res, used = await orch.query_three_tier_cascade("Build app")
    assert launched == [True]
    assert res == "Web response OK"
    assert used == "gemini-4-neon"


@pytest.mark.asyncio
async def test_three_tier_cascade_api_pool_5_keys_and_local_gpu_fallback(monkeypatch, tmp_path: Path):
    from core import orchestrator as orch_mod
    from core.config import ExecutionPolicyConfig, ExecutionProfile

    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.air_gapped = False
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.API_MIXED, cross_provider_fallback=True)
    orch._last_local_model = "deepseek-r1:14b"

    # Tier 1 fails
    orch.browser_engine = MagicMock()
    orch.browser_engine.is_ready = True

    async def _fail_web(prompt: str, model_id: str) -> str:
        raise RuntimeError("CDP disconnected")

    orch.browser_engine.query = _fail_web

    # Tier 2: 5 keys in mesh, all fail with 429/503 -> must try up to 5 keys and fall back to Tier 3 Ollama
    fake_mesh = QuotaMesh(state_path=tmp_path / "quota_api_pool.json")
    fake_mesh.sync_active_accounts([
        SimpleNamespace(
            id=f"gem-{i}",
            provider="gemini",
            auth_type="api_key",
            api_key=f"AIzaKey{i}",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[SimpleNamespace(id="gemini-3.8-flash", status="active")],
        )
        for i in range(6)  # 6 keys in pool -> _query_api_provider caps at 5 attempts
    ])
    monkeypatch.setattr(orch_mod, "mesh", fake_mesh)

    api_calls = []

    async def _fake_query_api(provider: str, model_id: str, prompt: str, req_id: str = "") -> str:
        api_calls.append(model_id)
        if model_id == "gemini-3-flash-preview":
            # Simulate 6-key exhaustion (429/503)
            raise RuntimeError("HTTP 429/503 exhausted across 6 keys")
        if model_id == "gemini-4-neon":
            return "Tier 2 API recovered"
        raise RuntimeError("Not reached")

    orch._query_api_provider = _fake_query_api
    res2, used2 = await orch.query_three_tier_cascade("Test Tier 2")
    assert res2 == "Tier 2 API recovered"
    assert used2 == "gemini-4-neon"
    assert api_calls == ["gemini-3-flash-preview", "gemini-4-neon"]

    # Now make all Tier 2 API models fail -> must fall back to Tier 3 Ollama and unload previous 14B model
    async def _fail_all_api(provider: str, model_id: str, prompt: str, req_id: str = "") -> str:
        raise RuntimeError("HTTP 503 all API keys down")

    orch._query_api_provider = _fail_all_api

    unloaded = []
    orch.ollama = MagicMock()

    async def _list_ol():
        return ["qwen2.5-coder:14b", "deepseek-r1:14b"]

    async def _unload_ol(m: str):
        unloaded.append(m)
        return True

    async def _send_ol(prompt: str, model: str = ""):
        return f"Local GPU output from {model}"

    orch.ollama.list_models = _list_ol
    orch.ollama.unload_model = _unload_ol
    orch.ollama.send_prompt = _send_ol

    res3, used3 = await orch.query_three_tier_cascade("Test Tier 3")
    assert unloaded == ["deepseek-r1:14b"]
    assert res3 == "Local GPU output from qwen2.5-coder:14b"
    assert used3 == "ollama/qwen2.5-coder:14b"


@pytest.mark.asyncio
async def test_autonomous_pipeline_rework_error_preserves_existing_modules(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.pipeline.gemini_decision.route_task", lambda t: _async_val({
        "source": "fallback",
        "needs_clarification": False,
        "clarification_questions": [],
        "needs_architect": True,
        "suggested_roles": [],
    }))
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))
    monkeypatch.setattr("core.pipeline.search_solution", lambda q, max_results=4: _async_val(""))

    review_calls = 0

    class _ResilientFakeOrch:
        async def get_available_models(self):
            return {"gemini-advanced", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            nonlocal review_calls
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "Two modules",
                    "modules": [
                        {"role": "mod_ok", "files": ["good.py"], "instructions": "write good.py"},
                        {"role": "mod_bad", "files": ["flaky.py"], "instructions": "write flaky.py"},
                    ],
                })
            if "-review" in req_id and "-final" not in req_id:
                review_calls += 1
                return json.dumps({
                    "verdict": "REJECT",
                    "summary": "Fix flaky.py",
                    "module_feedback": {"flaky.py": "Improve flaky.py"},
                })
            if "-final" in req_id:
                raise RuntimeError("Final review network drop")
            if "-rework" in req_id:
                raise RuntimeError("Rework crashed on flaky.py")
            if "good.py" in prompt:
                return "```python:good.py\nOK = True\n```"
            return "```python:flaky.py\nFLAKY = 1\n```"

    pipe = AutonomousPipeline(_ResilientFakeOrch())
    res = await pipe.run("Build two modules", workspace_dir=str(tmp_path))

    # Existing modules must NOT be wiped and pipeline must return structured result instead of raising
    assert (tmp_path / "good.py").is_file()
    assert "OK = True" in (tmp_path / "good.py").read_text(encoding="utf-8")
    assert "good.py" in res["files"]
    assert res["status"] in ("approved", "failed")


@pytest.mark.asyncio
async def test_three_tier_cascade_skips_ollama_on_constrained_hardware(monkeypatch):
    from core import orchestrator as orch_mod
    from core.config import ExecutionPolicyConfig, ExecutionProfile

    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.air_gapped = False
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.API_MIXED, cross_provider_fallback=True)
    orch.browser_engine = None
    monkeypatch.setattr(orch_mod, "mesh", QuotaMesh())

    async def _no_models():
        return set()

    orch.get_available_models = _no_models

    orch.ollama = MagicMock()

    async def _empty_ol():
        return []

    orch.ollama.list_models = _empty_ol

    # Simulate weak hardware (no GPU, 8GB RAM, no Ollama models) -> skips Tier 3 cleanly
    monkeypatch.setattr(
        "core.hardware_advisor.get_hardware_advice",
        lambda online, models: {"vram_gb": 0.0, "total_ram_gb": 8.0, "recommended": {"coder": "qwen2.5-coder:3b"}},
    )
    with pytest.raises(RuntimeError, match="Все 3 уровня каскада"):
        await orch.query_three_tier_cascade("Test constrained")


def test_per_loop_locks_avoid_different_loop_errors():
    import asyncio
    from core.browser_launcher import BrowserLauncher
    from core.browser_session import BrowserSessionEngine
    from core.drivers.gemini_web_cookies import GeminiWebCookiesDriver
    from core.ollama_launcher import OllamaLauncher

    bl = BrowserLauncher()
    ol = OllamaLauncher()
    bs = BrowserSessionEngine()
    gwc = GeminiWebCookiesDriver(account_id="acc1", secure_1psid="sid")

    async def _acquire_all():
        async with bl._get_lock():
            pass
        async with ol._get_lock():
            pass
        async with bs.lock:
            pass
        async with bs._get_lock("acc1"):
            pass
        async with gwc._lock:
            pass

    # Running across two separate event loops must NOT raise "attached to a different event loop"
    asyncio.run(_acquire_all())
    asyncio.run(_acquire_all())


@pytest.mark.asyncio
async def test_vasya_self_expansion_and_clarify_timeout_default(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ZCA_CLARIFY_TIMEOUT_S", "0.05")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("core.drivers.gemini_decision._resolve_google_api_key", lambda: None)
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))

    captured_arch_prompts = []

    class _VasyaOrch:
        async def get_available_models(self):
            return {"gemini-advanced", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            if "-arch" in req_id:
                captured_arch_prompts.append(prompt)
                return json.dumps({
                    "compressed_spec": "Rich 3D aquarium",
                    "modules": [{"role": "core", "files": ["index.html"], "instructions": "build aquarium"}],
                })
            if "-review" in req_id or "-final" in req_id:
                return json.dumps({"verdict": "APPROVE", "summary": "Great", "module_feedback": {}})
            return "```html:index.html\n<!doctype html><html><body>Aquarium</body></html>\n```"

    async def _never_replies(questions):
        import asyncio
        await asyncio.sleep(1.0)
        return "late"

    pipe = AutonomousPipeline(_VasyaOrch(), ask_user_cb=_never_replies)
    res = await pipe.run("сделай супер крутой аквариум", workspace_dir=str(tmp_path))

    assert res["status"] == "approved"
    assert (tmp_path / "index.html").is_file()
    assert any("Авто-разворачивание" in p and "Дефолт стека" in p for p in captured_arch_prompts)


@pytest.mark.asyncio
async def test_universal_vasya_domain_classification_and_dynamic_rubric(tmp_path: Path, monkeypatch):
    from core.drivers.gemini_decision import classify_task_domain

    assert classify_task_domain("сделай 3d сцену с освещением") == "3d_graphics"
    assert classify_task_domain("сделай telegram бота на fastapi") == "bot_backend"
    assert classify_task_domain("напиши cli утилиту для парсинга") == "cli_tool"

    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("core.drivers.gemini_decision._resolve_google_api_key", lambda: None)

    seen_module_prompts = []
    seen_review_prompts = []

    class _RubricOrch:
        async def get_available_models(self):
            return {"gemini-advanced", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "CLI parser tool",
                    "quality_rubric": [
                        "Поддержка --help и ненулевого exit code при ошибке",
                        "Безопасная обработка отсутствующего входного файла",
                        "Отсутствие TODO-заглушек в коде",
                        "Валидный вывод JSON при флаге --json",
                    ],
                    "modules": [{"role": "cli", "files": ["cli.py"], "instructions": "implement cli"}],
                })
            if "-review" in req_id or "-final" in req_id:
                seen_review_prompts.append(prompt)
                return json.dumps({"verdict": "APPROVE", "summary": "Rubric satisfied", "module_feedback": {}})
            seen_module_prompts.append(prompt)
            return "```python:cli.py\nimport sys\nprint('ok')\n```"

    pipe = AutonomousPipeline(_RubricOrch())
    res = await pipe.run("напиши cli утилиту", workspace_dir=str(tmp_path))

    assert res["status"] == "approved"
    assert any("Поддержка --help" in p and "КРИТЕРИИ КАЧЕСТВА" in p for p in seen_module_prompts)
    assert any("РУБРИКА КАЧЕСТВА" in p and "Валидный вывод JSON" in p for p in seen_review_prompts)


@pytest.mark.asyncio
async def test_hard_gate_contract_loop_guard_stops_futile_escalation(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.pipeline.search_solution", lambda q, max_results=3: _async_val(""))

    call_log = []

    class _ContractFailOrch:
        async def get_available_models(self):
            return {"ollama/qwen2.5-coder:14b", "gemini-3.8-flash", "gemini-advanced"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            call_log.append(req_id)
            if "-force" in req_id:
                # Direct contract recovery succeeds immediately without looping through remaining tiers!
                return "```python:widget.py\nREADY = True\n```"
            # Simulate repeated empty/contract failures
            return "Я не понял формат ответа, уточните пожалуйста."

    pipe = AutonomousPipeline(_ContractFailOrch())
    await pipe._refresh_available_models()
    used_tier, written, errs = await pipe._run_module_file(
        role="core",
        target_file="widget.py",
        instructions="create widget",
        compressed_spec="widget spec",
        workspace=tmp_path,
        req_id="guard",
        start_tier=0,
    )

    assert written == ["widget.py"]
    assert errs == []
    # Must stop after 2 regular failures + 1 forced recovery (total 3 calls, NOT 6+ calls across all tiers)
    assert len(call_log) == 3
    assert call_log[-1].endswith("-force")


def test_parse_generated_files_handles_unclosed_fence_and_raw_source():
    from core.audit import LocalHardGate
    from core.pipeline import _parse_generated_files

    unclosed = "```javascript:js/env.js\nexport function createEnv(scene) {\n  return scene;\n}"
    blocks = LocalHardGate.extract_code_blocks(unclosed)
    assert len(blocks) == 1
    assert blocks[0][1] == "js/env.js"
    parsed_unclosed = _parse_generated_files(unclosed, ["js/env.js"])
    assert "js/env.js" in parsed_unclosed
    assert "createEnv(scene)" in parsed_unclosed["js/env.js"]

    raw_js = "import { createEnv } from './env.js';\nexport function initApp(root) {\n  return createEnv(root);\n}"
    parsed_raw = _parse_generated_files(raw_js, ["js/app.js"])
    assert "js/app.js" in parsed_raw
    assert "initApp(root)" in parsed_raw["js/app.js"]

    chatter = "Я не понял формат ответа, уточните пожалуйста."
    assert _parse_generated_files(chatter, ["js/app.js"]) == {}


def test_summarize_existing_files_includes_signatures_and_imports(tmp_path: Path):
    from core.pipeline import _summarize_existing_files

    (tmp_path / "js").mkdir(parents=True, exist_ok=True)
    (tmp_path / "js" / "feeding.js").write_text(
        "import { clamp } from './utils.js';\n"
        "export function createFeedingSystem(scene, tankBounds, sandHeightAt) {\n"
        "  return { dropFood: (x, z) => x + z };\n"
        "}\n",
        encoding="utf-8",
    )
    summary = _summarize_existing_files(tmp_path)
    assert "js/feeding.js" in summary
    assert "import { clamp } from './utils.js'" in summary
    assert "createFeedingSystem(scene, tankBounds, sandHeightAt)" in summary


@pytest.mark.asyncio
async def test_rework_and_force_prompt_preserve_disk_file_existing_ctx_feedback_and_rubric(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.pipeline.search_solution", lambda q, max_results=3: _async_val(""))

    (tmp_path / "env.js").write_text("export function getFloorY(x, z) { return 0; }\n", encoding="utf-8")
    (tmp_path / "main.js").write_text("export function oldMain() { return 1; }\n", encoding="utf-8")

    seen_prompts = []

    class _ReworkForceOrch:
        async def get_available_models(self):
            return {"gemini-3.8-flash", "gemini-advanced"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            seen_prompts.append((req_id, prompt))
            if "-force" in req_id:
                return "```javascript:main.js\nimport { getFloorY } from './env.js';\nexport function main() { return getFloorY(0, 0); }\n```"
            return "Не удалось сгенерировать блок, поясните детали."

    pipe = AutonomousPipeline(_ReworkForceOrch())
    await pipe._refresh_available_models()
    _, written, errs = await pipe._run_module_file(
        role="app",
        target_file="main.js",
        instructions="update main",
        compressed_spec="app spec",
        workspace=tmp_path,
        req_id="rw-rework",
        start_tier=1,
        external_feedback="Используй getFloorY из env.js",
        quality_rubric=["Импорты и экспорты должны совпадать", "Без заглушек"],
    )

    assert written == ["main.js"]
    assert errs == []
    force_prompts = [p for rid, p in seen_prompts if "-force" in rid]
    assert len(force_prompts) == 1
    fp = force_prompts[0]
    assert "getFloorY(x, z)" in fp
    assert "oldMain()" in fp
    assert "Используй getFloorY из env.js" in fp
    assert "Импорты и экспорты должны совпадать" in fp


@pytest.mark.asyncio
async def test_honest_routing_reasons_no_fake_downgrade_and_real_timeout_reason(monkeypatch, caplog, tmp_path: Path):
    from core import orchestrator as orch_mod
    from core.config import ExecutionPolicyConfig, ExecutionProfile

    caplog.set_level("INFO")
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.air_gapped = False
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.API_MIXED, cross_provider_fallback=True)

    # 1. Normal Tier 1 success -> NO fake downgrade messages, fallback_reason is None
    orch.browser_engine = MagicMock()
    orch.browser_engine.is_ready = True

    async def _ok_web(prompt: str, model_id: str) -> str:
        return "Web OK"

    orch.browser_engine.query = _ok_web
    res1, used1 = await orch.query_three_tier_cascade("Hello")
    assert res1 == "Web OK"
    assert used1 == "gemini-4-neon"
    assert orch._last_route_meta["downgraded"] is False
    assert orch._last_route_meta["fallback_reason"] is None
    assert "Штатный Web-first" in orch._last_route_meta["selection_reason"]

    # 2. Real timeout on Tier 1 -> honest fallback_reason recorded in meta and logs
    async def _timeout_web(prompt: str, model_id: str) -> str:
        raise TimeoutError("CDP timeout 12s")

    orch.browser_engine.query = _timeout_web
    fake_mesh = QuotaMesh(state_path=tmp_path / "quota_honest.json")
    fake_mesh.sync_active_accounts([
        SimpleNamespace(
            id="gem-1",
            provider="gemini",
            auth_type="api_key",
            api_key="AIzaValidTestKey",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[SimpleNamespace(id="gemini-3.8-flash", status="active")],
        )
    ])
    monkeypatch.setattr(orch_mod, "mesh", fake_mesh)

    async def _ok_api(provider: str, model_id: str, prompt: str, req_id: str = "") -> str:
        return "API OK"

    orch._query_api_provider = _ok_api
    res2, used2 = await orch.query_three_tier_cascade("Hello again")
    assert res2 == "API OK"
    assert used2 == "gemini-3-flash-preview"
    assert orch._last_route_meta["downgraded"] is True
    assert "CDP timeout 12s" in orch._last_route_meta["fallback_reason"]
    assert any("actual=gemini-3-flash-preview" in rec.message and "CDP timeout 12s" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_pipeline_records_routing_decisions_and_exposes_in_result(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("core.drivers.gemini_decision._resolve_google_api_key", lambda: None)

    class _CleanOrch:
        async def get_available_models(self):
            return {"gemini-advanced", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "Simple util",
                    "modules": [{"role": "util", "files": ["util.py"], "instructions": "write util"}],
                })
            if "-review" in req_id or "-final" in req_id:
                return json.dumps({"verdict": "APPROVE", "summary": "OK", "module_feedback": {}})
            return "```python:util.py\nVAL = 42\n```"

    pipe = AutonomousPipeline(_CleanOrch())
    res = await pipe.run("Create utility function with clean tests", workspace_dir=str(tmp_path))

    assert res["status"] == "approved"
    assert res["downgraded"] is False
    assert len(res["routing_decisions"]) >= 3
    assert all(d["fallback_reason"] is None for d in res["routing_decisions"])


async def _async_val(v):
    return v
