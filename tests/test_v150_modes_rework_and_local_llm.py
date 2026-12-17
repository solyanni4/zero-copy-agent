"""Comprehensive unit tests for zero-copy-agent v1.5.0:
- orchestration modes (auto / full_zca / manual), manual chain ordering, role overrides, failure policy & Data Dir presets
- IDE -> ZCA targeted rework loop (execute_ide_rework, MCP zca_rework_from_ide, /api/pipeline/rework) & max_reworks cap
- Ollama installation/pull fixes (base_url /v1 strip, Windows _spawn_serve flags, CLI pull fallback, install_ollama fallback)
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_orchestration_modes_and_presets_persist_in_data_dir(tmp_path: Path, monkeypatch):
    from core.config import (
        AppConfig,
        ManualChainPreset,
        ManualChainStep,
        load_config,
        normalize_orchestration_mode,
        resolve_manual_chain_candidates,
        save_config,
    )

    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CONFIG_PATH", raising=False)

    assert normalize_orchestration_mode("auto") == "auto"
    assert normalize_orchestration_mode("cascade") == "full_zca"
    assert normalize_orchestration_mode("full_zca") == "full_zca"
    assert normalize_orchestration_mode("manual") == "manual"

    cfg = AppConfig()
    cfg.orchestration.mode = "manual"
    cfg.orchestration.on_step_failure = "stop"
    cfg.orchestration.max_ide_reworks = 3
    cfg.orchestration.role_overrides = {"auditor": "gemini-4-neon"}
    cfg.orchestration.manual_chain = [
        ManualChainStep(contour="google:gemini-web", model="gemini-4-hydrogen", enabled=True),
        ManualChainStep(contour="local:ollama", model="qwen2.5-coder:14b", enabled=True),
        ManualChainStep(contour="google:aistudio", model="gemini-3.8-flash", enabled=False),
    ]
    cfg.orchestration.active_preset = "web-then-local"
    cfg.orchestration.presets["web-then-local"] = ManualChainPreset(
        name="web-then-local",
        steps=cfg.orchestration.manual_chain,
        role_overrides=cfg.orchestration.role_overrides,
        on_step_failure="stop",
    )
    assert save_config(cfg) is True

    reloaded = load_config()
    assert reloaded.orchestration.mode == "manual"
    assert reloaded.orchestration.on_step_failure == "stop"
    assert reloaded.orchestration.max_ide_reworks == 3
    assert reloaded.orchestration.active_preset == "web-then-local"
    assert "web-then-local" in reloaded.orchestration.presets

    # With local_llm_enabled=True -> preserves exact order (role_override first, then enabled steps)
    cands_on = resolve_manual_chain_candidates(reloaded, role_tag="auditor")
    assert cands_on == [
        ("google:gemini-web", "gemini-4-neon"),
        ("google:gemini-web", "gemini-4-hydrogen"),
        ("local:ollama", "ollama/qwen2.5-coder:14b"),
    ]

    # With local_llm_enabled=False -> local:ollama is excluded everywhere including manual chain
    reloaded.execution.local_llm_enabled = False
    reloaded.policies.local_llm_enabled = False
    cands_off = resolve_manual_chain_candidates(reloaded, role_tag="coder")
    assert all(c != "local:ollama" and not m.startswith("ollama/") for c, m in cands_off)
    assert cands_off == [("google:gemini-web", "gemini-4-hydrogen")]


@pytest.mark.asyncio
async def test_manual_mode_chain_order_and_on_step_failure_next_vs_stop(monkeypatch):
    from core.config import ManualChainStep, OrchestrationConfig, config as app_cfg
    from core.pipeline import AutonomousPipeline, ManualChainStoppedError, resolve_tier_model

    saved_orch = app_cfg.orchestration.model_copy(deep=True)
    saved_exec_loc = app_cfg.execution.local_llm_enabled
    saved_pol_loc = app_cfg.policies.local_llm_enabled
    try:
        app_cfg.execution.local_llm_enabled = True
        app_cfg.policies.local_llm_enabled = True
        app_cfg.orchestration = OrchestrationConfig(
            mode="manual",
            manual_chain=[
                ManualChainStep(contour="google:gemini-web", model="gemini-4-neon", enabled=True),
                ManualChainStep(contour="google:gemini-web", model="gemini-4-hydrogen", enabled=True),
                ManualChainStep(contour="local:ollama", model="ollama/qwen2.5-coder:14b", enabled=True),
            ],
            role_overrides={"coder": "gemini-4-hydrogen"},
            on_step_failure="next",
        )

        # Role override chooses gemini-4-hydrogen first for coder
        assert resolve_tier_model(2, role_tag="coder") == "gemini-4-hydrogen"
        assert resolve_tier_model(2, role_tag="coder", exclude_models={"gemini-4-hydrogen"}) == "gemini-4-neon"

        calls = []

        class FakeOrch:
            execution_policy = app_cfg.execution
            ollama = object()
            browser_engine = None

            async def query(self, prompt, model_id, req_id="", **kwargs):
                calls.append(model_id)
                if model_id == "gemini-4-neon":
                    raise RuntimeError("web timeout")
                return "def ok():\n    return 1\n"

        pipe = AutonomousPipeline(FakeOrch())
        res = await pipe._call_model("hello", "gemini-4-neon", req_id="t1", role_tag="architect")
        assert "def ok()" in res
        assert calls == ["gemini-4-neon", "gemini-4-hydrogen"]

        # When on_step_failure='stop', failure stops immediately without trying next model
        app_cfg.orchestration.on_step_failure = "stop"
        calls.clear()
        with pytest.raises(ManualChainStoppedError):
            await pipe._call_model("hello", "gemini-4-neon", req_id="t2", role_tag="architect")
        assert calls == ["gemini-4-neon"]
    finally:
        app_cfg.orchestration = saved_orch
        app_cfg.execution.local_llm_enabled = saved_exec_loc
        app_cfg.policies.local_llm_enabled = saved_pol_loc


@pytest.mark.asyncio
async def test_auto_vs_full_zca_needs_polish_behavior(tmp_path: Path, monkeypatch):
    from core.config import OrchestrationConfig, config as app_cfg
    from core.pipeline import AutonomousPipeline

    saved_orch = app_cfg.orchestration.model_copy(deep=True)
    try:
        class MockHybridOrch:
            execution_policy = app_cfg.execution
            ollama = None
            browser_engine = None

            async def get_available_models(self):
                return {"gemini-4-neon", "gemini-4-hydrogen", "gemini-3.8-flash"}

            async def query(self, prompt, model_id, req_id="", **kwargs):
                if "Главный Архитектор-аудитор" in prompt:
                    return json.dumps({
                        "verdict": "REJECT",
                        "summary": "Функционально работает, но нужна полировка градиента кнопки",
                        "module_feedback": {"app.py": "Сделать плавнее hover-состояние"},
                    })
                if "Главный Архитектор" in prompt:
                    return json.dumps({
                        "compressed_spec": "Создай модуль app.py",
                        "project_contract": "app.py -> run()",
                        "quality_rubric": ["Код валиден"],
                        "modules": [{"role": "core", "files": ["app.py"], "instructions": "Напиши run()"}],
                    })
                return "```python\ndef run():\n    return 'ok'\n```"

        # 1) auto mode -> Hard Gate passed + reviewer has polish comments -> returns needs_polish + polish_hints
        app_cfg.orchestration = OrchestrationConfig(mode="auto")
        ws_auto = tmp_path / "ws_auto"
        pipe_auto = AutonomousPipeline(MockHybridOrch())
        res_auto = await pipe_auto.run("Создай app.py с функцией run", str(ws_auto), req_id="auto1")
        assert res_auto["orchestration_mode"] == "auto"
        assert res_auto["status"] == "needs_polish"
        assert res_auto["needs_polish"] is True
        assert res_auto["polish_hints"] and res_auto["polish_hints"][0]["target"] == "app.py"
        assert (ws_auto / "app.py").is_file()

        # 2) full_zca mode -> runs rework inside ZCA and does NOT emit needs_polish
        app_cfg.orchestration = OrchestrationConfig(mode="full_zca")
        ws_full = tmp_path / "ws_full"
        pipe_full = AutonomousPipeline(MockHybridOrch())
        res_full = await pipe_full.run("Создай app.py с функцией run", str(ws_full), req_id="full1")
        assert res_full["orchestration_mode"] == "full_zca"
        assert res_full["needs_polish"] is False
        assert res_full["polish_hints"] == []
    finally:
        app_cfg.orchestration = saved_orch


@pytest.mark.asyncio
async def test_ide_rework_loop_and_max_reworks_cap(tmp_path: Path, monkeypatch):
    from core.pipeline import execute_ide_rework, reset_ide_rework_counters
    import core.mcp_server as mcp_mod
    from core.mcp_server import execute_tool, TOOLS_MANIFEST

    assert any(t["name"] == "zca_rework_from_ide" for t in TOOLS_MANIFEST)
    reset_ide_rework_counters()

    target_file = tmp_path / "calc.py"
    target_file.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    queries = []

    class FakeOrch:
        execution_policy = SimpleNamespace(local_llm_enabled=False, profile="web_only")
        ollama = None

        async def query(self, prompt, model_id, req_id="", **kwargs):
            queries.append((model_id, prompt))
            return "```python\ndef add(a: int, b: int) -> int:\n    return a + b\n```"

    orch = FakeOrch()

    # Iteration 1
    r1 = await execute_ide_rework(
        workspace_dir=str(tmp_path),
        target_file="calc.py",
        issues=["add(2, 3) возвращает -1 вместо 5"],
        task_id="rework-job-1",
        mode="auto",
        max_reworks=2,
        orchestrator=orch,
    )
    assert r1["ok"] is True
    assert r1["status"] == "reworked"
    assert r1["rework_count"] == 1
    assert r1["remaining_reworks"] == 1
    assert "return a + b" in target_file.read_text(encoding="utf-8")

    # Iteration 2 via MCP tool zca_rework_from_ide
    monkeypatch.setattr(mcp_mod, "_orchestrator", orch)
    raw_mcp = await execute_tool(
        "zca_rework_from_ide",
        {
            "workspace_dir": str(tmp_path),
            "target_file": "calc.py",
            "issues": ["Добавь docstring"],
            "task_id": "rework-job-1",
            "max_reworks": 2,
        },
    )
    r2 = json.loads(raw_mcp)
    assert r2["ok"] is True
    assert r2["rework_count"] == 2
    assert r2["remaining_reworks"] == 0

    # Iteration 3 -> blocked immediately by max_reworks=2 without invoking LLM
    calls_before = len(queries)
    r3 = await execute_ide_rework(
        workspace_dir=str(tmp_path),
        target_file="calc.py",
        issues=["Ещё одна правка"],
        task_id="rework-job-1",
        max_reworks=2,
        orchestrator=orch,
    )
    assert r3["ok"] is False
    assert r3["status"] == "rework_limit_reached"
    assert len(queries) == calls_before


@pytest.mark.asyncio
async def test_ollama_driver_v1_strip_cli_fallback_and_spawn_flags(monkeypatch):
    from core.drivers.ollama import OllamaDriver
    from core.ollama_launcher import OllamaLauncher

    drv = OllamaDriver(base_url="http://127.0.0.1:11434/v1")
    assert drv.base_url == "http://127.0.0.1:11434"

    # Windows _spawn_serve must NOT combine CREATE_NO_WINDOW and DETACHED_PROCESS
    launcher = OllamaLauncher()
    captured_kwargs = {}

    def fake_popen(cmd, **kwargs):
        captured_kwargs.update(kwargs)
        return SimpleNamespace(pid=9999)

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    launcher._spawn_serve(Path("C:/Ollama/ollama.exe"))
    if hasattr(subprocess, "DETACHED_PROCESS"):
        assert (captured_kwargs.get("creationflags", 0) & subprocess.DETACHED_PROCESS) == 0

    # pull_model falls back to CLI when HTTP /api/pull fails with ConnectError
    import httpx

    class FailingStreamClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, *a, **kw):
            raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("httpx.AsyncClient", FailingStreamClient)

    cli_called = []

    async def fake_cli_pull(clean_model, progress_cb=None, cancel_event=None):
        cli_called.append(clean_model)
        if progress_cb:
            progress_cb({"model": clean_model, "status": "success", "percent": 100, "percent_float": 100.0})
        return True

    monkeypatch.setattr(drv, "_pull_model_via_cli", fake_cli_pull)
    ok = await drv.pull_model("qwen2.5-coder:7b")
    assert ok is True
    assert cli_called == ["qwen2.5-coder:7b"]
