"""Regression tests for attribution banner strip, web watchdog, hybrid auto-profile, fallback_to_ide, and /v1/ui/stop."""
from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient


def test_strip_zca_attribution_banner_fixes_boids_js_hard_gate(tmp_path: Path):
    from core.audit import deterministic_pre_fix, strip_zca_attribution_banner, validator_registry
    from core.pipeline import _parse_generated_files

    bad_resp = (
        "**[zero-copy-agent | Gemini 4 Hydrogen]**\n"
        "```javascript:src/boids.js\n"
        "export function updateBoids(dt) {\n"
        "  return dt * 1.0;\n"
        "}\n"
        "```"
    )
    cleaned = strip_zca_attribution_banner(bad_resp)
    assert "[zero-copy-agent" not in cleaned

    parsed = _parse_generated_files(bad_resp, ["src/boids.js"])
    assert "src/boids.js" in parsed
    assert "**[zero-copy-agent" not in parsed["src/boids.js"]

    # Direct pre-fix when banner leaks inside file content
    leaked = "**[zero-copy-agent | gemma-4-31b-it]**\nexport const x = 1;\n"
    fixed = deterministic_pre_fix(leaked, "src/boids.js")
    assert fixed.startswith("export const x = 1;")

    js_path = tmp_path / "boids.js"
    js_path.write_text(fixed, encoding="utf-8")
    vr = validator_registry.validate("boids.js", fixed, workspace=tmp_path)
    assert vr.is_blocking() is False


@pytest.mark.asyncio
async def test_pipeline_passes_inject_signature_false_to_orchestrator():
    from core.pipeline import AutonomousPipeline

    seen_kwargs = []

    class _Orch:
        async def query(self, prompt: str, model_id: str, req_id: str = "", **kwargs) -> str:
            seen_kwargs.append(kwargs)
            return "ok"

    pipe = AutonomousPipeline(_Orch())
    await pipe._call_model("hello", "gemini-4-hydrogen", req_id="r1", stage="model_call", tier=2)
    assert seen_kwargs
    assert seen_kwargs[0].get("inject_signature") is False


@pytest.mark.asyncio
async def test_gemini_and_aistudio_watchdog_stall_timeout(monkeypatch):
    from core.drivers.aistudio import AIStudioRateLimitError, AIStudioWebDriver
    from core.drivers.gemini import GeminiDriver

    monkeypatch.setenv("ZCA_WEB_WATCHDOG_TIMEOUT_S", "20")
    monkeypatch.setenv("ZCA_WEB_STALL_TIMEOUT_S", "2")

    async def _fast_sleep(_s: float):
        return None

    monkeypatch.setattr("core.drivers.gemini.asyncio.sleep", _fast_sleep)
    monkeypatch.setattr("core.drivers.aistudio.asyncio.sleep", _fast_sleep)

    # 1. GeminiDriver raises TimeoutError on stalled Stop button
    class _StalledGeminiPage:
        url = "https://gemini.google.com/app"

        def __init__(self):
            self.keyboard = types.SimpleNamespace(press=AsyncMock())

        async def wait_for_selector(self, sel: str, timeout: int = 3000):
            return types.SimpleNamespace(click=AsyncMock())

        async def evaluate(self, script: str, arg=None):
            return ""

        async def query_selector(self, sel: str):
            if "Stop" in sel:
                return object()
            return None

        async def query_selector_all(self, sel: str):
            return []

    g_drv = GeminiDriver(_StalledGeminiPage())
    with pytest.raises(TimeoutError, match="Watchdog"):
        await g_drv.send_prompt("build aquarium")

    # 2. AIStudioWebDriver raises AIStudioRateLimitError on stalled Stop button
    class _StalledAIStudioPage:
        url = "https://aistudio.google.com/prompts/new_chat"

        def __init__(self):
            self.keyboard = types.SimpleNamespace(press=AsyncMock())

        async def goto(self, url: str, **kwargs):
            self.url = url

        async def wait_for_selector(self, sel: str, timeout: int = 2500):
            return types.SimpleNamespace(fill=AsyncMock())

        async def query_selector(self, sel: str):
            if "ServiceLogin" in sel or 'has-text("Sign in")' in sel:
                return None
            if "Stop" in sel:
                return object()
            return None

        async def evaluate(self, script: str, arg=None):
            if "ms-error" in script:
                return ""
            return 0

    a_drv = AIStudioWebDriver(_StalledAIStudioPage())
    with pytest.raises(AIStudioRateLimitError, match="Watchdog stall"):
        await a_drv.send_prompt("build aquarium", model="gemini-4-neon", stall_timeout_s=2.0)


def test_resolve_effective_execution_profile_hybrid_vs_web_only(tmp_path: Path, monkeypatch):
    from core.config import (
        ExecutionPolicyConfig,
        ExecutionProfile,
        detect_installed_local_ollama_models,
        is_provider_enabled_by_policy,
        resolve_effective_execution_profile,
    )

    pol_auto = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_ONLY, auto_select_hybrid=True, explicit_web_only=False)
    assert resolve_effective_execution_profile(pol_auto, local_models_found=True) == ExecutionProfile.HYBRID
    assert resolve_effective_execution_profile(pol_auto, local_models_found=False) == ExecutionProfile.WEB_ONLY

    pol_explicit = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_ONLY, auto_select_hybrid=True, explicit_web_only=True)
    assert resolve_effective_execution_profile(pol_explicit, local_models_found=True) == ExecutionProfile.WEB_ONLY

    assert is_provider_enabled_by_policy("ollama", auth_type="local", policy=ExecutionPolicyConfig(profile=ExecutionProfile.HYBRID))[0] is True
    assert is_provider_enabled_by_policy("gemini", auth_type="browser_session", policy=ExecutionPolicyConfig(profile=ExecutionProfile.HYBRID))[0] is True

    # Disk manifest scanner detects non-embed local models without HTTP calls
    man = tmp_path / "manifests" / "registry.ollama.ai" / "library" / "qwen2.5-coder"
    man.mkdir(parents=True)
    (man / "14b").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path))
    detected = detect_installed_local_ollama_models()
    assert "qwen2.5-coder:14b" in detected


@pytest.mark.asyncio
async def test_pipeline_fallback_to_ide_notice_and_ui_stop(tmp_path: Path, monkeypatch):
    import core.mcp_server as mcp_mod
    from core.activity_tracker import activity_tracker
    from core.pipeline import AutonomousPipeline
    import main as main_mod

    activity_tracker.clear_ide_fallback_notice()
    monkeypatch.setattr("core.pipeline.gemini_decision.route_task", lambda t: _async_val({
        "source": "fallback", "needs_clarification": False, "clarification_questions": [],
        "needs_architect": True, "suggested_roles": [],
    }))
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))

    class _ExhaustedOrch:
        async def get_available_models(self):
            return {"gemini-4-neon", "gemini-4-hydrogen", "gemini-3.8-flash"}

        async def query(self, prompt: str, model_id: str, req_id: str = "", **kwargs) -> str:
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "Build widget",
                    "modules": [{"role": "ui", "files": ["widget.py"], "instructions": "write widget"}],
                })
            return "error Permission denied. Please check your account permissions."

    pipe = AutonomousPipeline(_ExhaustedOrch())
    res = await pipe.run("Build widget", workspace_dir=str(tmp_path), req_id="pipe-ide-fb")
    assert res["status"] == "fallback_to_ide"
    assert res["compute_owner"] == "ide_fallback"
    assert res["fallback_reason"]
    notice = activity_tracker.get_ide_fallback_notice()
    assert notice and notice["active"] is True

    # Verify /v1/ui/stop cancels active MCP pipeline task cleanly
    orig_tasks = dict(mcp_mod._pipeline_tasks)
    orig_jobs = dict(mcp_mod._pipeline_jobs)
    try:
        async def _slow_task():
            await asyncio.sleep(30)

        t = asyncio.create_task(_slow_task())
        mcp_mod._pipeline_jobs["pipe-stoptest"] = {"job_id": "pipe-stoptest", "status": "running", "logs": []}
        mcp_mod._pipeline_tasks["pipe-stoptest"] = t
        assert mcp_mod.get_active_jobs_count() >= 1

        client = TestClient(main_mod.app)
        resp = client.post("/v1/ui/stop")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["cancelled_pipelines"] >= 1
        assert mcp_mod._pipeline_jobs["pipe-stoptest"]["status"] == "stopped"
        try:
            await t
        except asyncio.CancelledError:
            pass
    finally:
        mcp_mod._pipeline_tasks.clear()
        mcp_mod._pipeline_tasks.update(orig_tasks)
        mcp_mod._pipeline_jobs.clear()
        mcp_mod._pipeline_jobs.update(orig_jobs)
        activity_tracker.clear_ide_fallback_notice()


async def _async_val(val):
    return val
